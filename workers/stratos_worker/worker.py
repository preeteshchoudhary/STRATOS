"""One bounded worker slot per process. PostgreSQL persists every accepted job."""
import argparse
import contextlib
import fcntl
import os
import signal
import threading
import time

from pathlib import Path
from uuid import UUID

from .preflight import check
from .build import build
from .process import OperationError, cancellation
from .runtime import Engine, launch, reconcile_exits
from .route_publication import RoutePublisher
from .rolling import Policy
from .rolling_runtime import replace_release
from .scan import ScanRejected


class LostLease(OperationError):
    pass


@contextlib.contextmanager
def node_slot(node):
    # One reconciliation loop per enrolled daemon, including local cleanup.
    if not node:
        yield
        return
    state = Path(os.environ["STRATOS_NODE_STATE"])
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (state / (str(UUID(node)) + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@contextlib.contextmanager
def node_heartbeat(engine, node, scalar):
    if engine is None:
        yield
        return

    def report():
        return scalar("SELECT report_execution_node(%s,%s,%s)", (node, engine.cpu, engine.memory))

    if not report():
        raise OperationError("runtime node heartbeat rejected")
    finished = threading.Event()

    def refresh():
        while not finished.wait(5):
            try:
                if not report():
                    print("runtime node heartbeat rejected", flush=True)
            except Exception as exc:
                print(f"runtime node heartbeat failed: {type(exc).__name__}", flush=True)

    pulse = threading.Thread(target=refresh, daemon=True)
    pulse.start()
    try:
        yield
    finally:
        finished.set()
        pulse.join(timeout=15)


@contextlib.contextmanager
def job_notifications(stage, connect, database_error, stop):
    """Wake on committed jobs while polling for leases, drains, and missed events."""
    connection = None

    def listen():
        nonlocal connection
        connection = connect(autocommit=True, connect_timeout=2, options="-c statement_timeout=2000")
        # The caller passes one of the argparse stage choices.
        channel = {"build": "stratos_build_jobs", "runtime": "stratos_runtime_jobs"}[stage]
        connection.execute("LISTEN " + channel)

    def disconnect():
        nonlocal connection
        if connection is not None:
            connection.close()
            connection = None

    def wait():
        if not stop.is_set():
            try:
                if connection is None:
                    listen()
                    # Poll as soon as subscribed to cover jobs committed before LISTEN.
                    return
                with contextlib.closing(connection.notifies(timeout=1, stop_after=1)) as events:
                    next(events, None)
                return
            except database_error:
                disconnect()
        stop.wait(1)

    try:
        yield wait
    finally:
        disconnect()


def database_interrupted(error):
    # Client-side transport failures have no SQLSTATE. Server-side connection
    # failures and shutdowns have SQLSTATEs; query and permission errors remain fatal.
    state = error.sqlstate
    return state is None or state.startswith("08") or state in {"57P01", "57P02", "57P03"}


def main():
    args = argparse.ArgumentParser()
    args.add_argument("stage", choices=["build","runtime"])
    args.add_argument("--once", action="store_true")
    args.add_argument("--check", action="store_true", help="verify configuration without claiming work")
    options = args.parse_args()
    check(options.stage)
    import psycopg
    from psycopg.types.json import Jsonb
    stop = threading.Event()
    for sig in (signal.SIGTERM,signal.SIGINT):
        signal.signal(sig,lambda *_: stop.set())
    engine = Engine() if options.stage == "runtime" else None
    node = os.environ["STRATOS_NODE_ID"] if engine else None

    def scalar(query, params):
        with psycopg.connect(connect_timeout=4, options="-c statement_timeout=8000") as conn:
            return conn.execute(query,params).fetchone()[0]

    role = "stratos_executor" if engine else "stratos_builder"
    if not scalar("SELECT pg_has_role(session_user,%s::name,'MEMBER')", (role,)):
        raise OperationError("database login lacks the worker role")
    if options.check:
        print(f"{options.stage} local dependencies and database role verified")
        return
    with (node_slot(node), node_heartbeat(engine, node, scalar),
          job_notifications(options.stage, psycopg.connect, psycopg.Error, stop) as wait_for_work):
        publisher = None
        if engine:
            route_path = os.environ.get("STRATOS_ROUTE_FILE")
            acknowledgement_path = os.environ.get("STRATOS_ROUTE_ACK_FILE")
            metrics_path = os.environ.get("STRATOS_ROUTER_METRICS_FILE")
            if bool(route_path) != bool(acknowledgement_path):
                raise OperationError("route snapshot and acknowledgement paths must be configured together")
            if metrics_path and not route_path:
                raise OperationError("router telemetry requires a private route publisher")
            if route_path:
                publisher = RoutePublisher(route_path, acknowledgement_path,
                                           hostname=os.environ.get("STRATOS_ROUTE_HOST"),
                                           metrics_path=metrics_path)
        rolling_enabled = engine is not None and os.environ.get("STRATOS_ROLLING_WORKER") == "1"
        if rolling_enabled and publisher is None:
            raise OperationError("rolling worker requires a private route publisher")
        while not stop.is_set():
            try:
                job = None
                if engine:
                    reconcile_exits(engine, scalar, node)
                    held = rolling_enabled and scalar("SELECT rolling_snapshot_held(%s)", (node,))
                    if not held and publisher:
                        publisher.reconcile(scalar, node)
                    if rolling_enabled:
                        job = scalar("SELECT claim_rolling_deployment_job(%s,%s,%s)",
                                     (node, engine.cpu, engine.memory))
                    if held and job is None:
                        if options.once:
                            return
                        stop.wait(1)
                        continue
                    if job is None:
                        retired = scalar("SELECT claim_deployment_cleanup(%s)", (node,))
                        if retired:
                            engine.cleanup(retired)
                            if not scalar("SELECT finish_deployment_cleanup(%s,%s)", (retired["id"], retired["token"])):
                                raise LostLease("cleanup acknowledgement expired")
                if job is None:
                    job = scalar("SELECT claim_deployment_job(%s,%s,%s,%s)",
                                 (options.stage,node,engine.cpu if engine else None,engine.memory if engine else None))
                if job:
                    finished = threading.Event()
                    lost = threading.Event()

                    def step(state,reason,result=None):
                        ok = scalar("SELECT record_deployment_step(%s,%s,%s,%s,%s,%s)",
                                    (job["id"],job["stage"],job["lease"],state,reason,Jsonb(result or {})))
                        if not ok:
                            raise LostLease("durable lease expired or superseded")

                    def heartbeat():
                        while not finished.wait(20):
                            try:
                                if stop.is_set():
                                    raise LostLease("worker stopping")
                                step("RENEW","lease renewed")
                            except Exception:
                                lost.set()
                                return

                    pulse = threading.Thread(target=heartbeat,daemon=True)
                    pulse.start()
                    deadline = time.monotonic() + 1800
                    token = cancellation.set(lambda: lost.is_set() or stop.is_set() or time.monotonic() > deadline)
                    try:
                        env_vars = None
                        if engine:
                            env_vars = scalar("SELECT read_deployment_env_vars(%s,%s)", (node, job["id"])) or {}
                        rolling = job.get("rolling")
                        if rolling:
                            def fence():
                                if lost.is_set() or stop.is_set() or time.monotonic() > deadline:
                                    raise LostLease("rolling worker stopping or lease lost")
                                step("RENEW", "rolling operation lease renewed")

                            base = rolling["base"]
                            policy = Policy(desired=job["replicas"], **rolling["policy"])
                            route = publisher.rolling_route(rolling["hostname"])
                            directory = Path(os.environ["STRATOS_NODE_STATE"]) / "rolling"
                            directory.mkdir(mode=0o700, exist_ok=True)
                            checkpoint = directory / (str(UUID(job["id"])) + ".json")
                            result = replace_release(engine, base, job, base["endpoints"], route,
                                                     policy, step, checkpoint_path=checkpoint, fence=fence,
                                                     env_vars=env_vars)
                            fence()
                            if not scalar("SELECT finish_rolling_deployment(%s,%s,%s)",
                                          (job["id"], job["lease"], Jsonb(result.endpoints))):
                                raise LostLease("rolling completion lease expired")
                            checkpoint.unlink(missing_ok=True)
                            print(f"PASS rolling deployment {job['id']} peak replicas={result.peak_replicas}",
                                  flush=True)
                        else:
                            if engine:
                                job["env_vars"] = env_vars
                            if not engine:
                                try:
                                    result = build(job, step)
                                except ScanRejected as rej:
                                    scalar("SELECT record_scan_finding(%s,%s,%s,%s,%s,%s,%s,%s)",
                                           (job["id"], "trivy", "rejected",
                                            rej.high_count, rej.critical_count, rej.secret_count, 0,
                                            rej.summary[:512]))
                                    raise
                                pkg_count = len((result.get("evidence") or {}).get("sbom", {}).get("packages") or [])
                                scalar("SELECT record_scan_finding(%s,%s,%s,%s,%s,%s,%s,%s)",
                                       (job["id"], "trivy", "passed", 0, 0, 0, pkg_count,
                                        f"Trivy scan clean; Syft generated {pkg_count} SPDX packages; Cosign signed"))
                            else:
                                result = launch(engine, job, step)
                            step("IMAGE_PUBLISHED" if not engine else "READY","verified stage completed",result)
                    except LostLease:
                        pass
                    except Exception as exc:
                        if isinstance(exc, psycopg.OperationalError) and database_interrupted(exc):
                            # A command or its final database write may have succeeded.
                            # Leave reconciliation to the durable lease instead of failing the job.
                            raise
                        if not lost.is_set() and not stop.is_set():
                            reason = str(exc) if isinstance(exc,OperationError) else type(exc).__name__
                            if job.get("rolling"):
                                # The live route can contain candidate replicas. Leave
                                # their reservation and checkpoint for recovery.
                                print(f"rolling deployment {job['id']} paused: {reason[:160]}", flush=True)
                            else:
                                with contextlib.suppress(LostLease):
                                    step("FAILED",reason[:256] or "stage failed")
                    finally:
                        cancellation.reset(token)
                        finished.set()
                        pulse.join(timeout=15)
                if options.once:
                    return
                if not job:
                    wait_for_work()
            except psycopg.OperationalError as exc:
                if options.once or not database_interrupted(exc):
                    raise
                print("database connection interrupted; waiting before reconciliation", flush=True)
                stop.wait(1)


if __name__ == "__main__":
    main()
