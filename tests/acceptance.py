"""Exercise a disposable Compose project. Requires a running Docker Engine."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "workers"))
from stratos_worker.route_publication import RoutePublisher

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "stratos-test-" + secrets.token_hex(6)
WEBHOOK_SECRET = secrets.token_hex(16)
ENV = {**os.environ, "STRATOS_PORT": "0", "STRATOS_DB_PORT": "0",
       "STRATOS_GITHUB_WEBHOOK_SECRET": WEBHOOK_SECRET}
WORKER_WAKE = os.environ.get("STRATOS_VERIFY_WORKER_WAKE") == "1"
SPEC = {"replicas": 1, "cpu_millis": 250, "memory_mib": 128}
CANARY_EVIDENCE = {}


def write_result_json(report: Path, payload: dict) -> Path:
    """Persist an acceptance JSON report, creating missing parent directories."""
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(payload, indent=2) + "\n")
    return report


def compose(*args, check=True):
    files = ["-f", "docker-compose.yml", "-f", "workers/local-db.yml"] if WORKER_WAKE else []
    return subprocess.run(["docker", "compose", "-p", PROJECT, *files, *args],
                          cwd=ROOT, env=ENV, capture_output=True, text=True,
                          check=check, timeout=900)


def sql(statement, user="stratos_owner", database="stratos"):
    return compose("exec", "-T", "postgres", "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
                   "-U", user, "-d", database, "-c", statement).stdout.strip()


def issue(tenant, user, role):
    result = compose("run", "--rm", "-T", "--no-deps", "operator", "issue-token", tenant, user, role)
    return result.stdout.strip(), result.stderr.split("token ID ")[-1].splitlines()[0].strip()


def request(base, method, path, token="", body=None, etag=None, key=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if key is not None:
        headers["Idempotency-Key"] = key
    if etag is not None:
        headers["If-Match"] = etag
    data = json.dumps(body).encode() if body is not None else None
    try:
        response = urlopen(Request(base + path, data, headers, method=method), timeout=8)
    except HTTPError as exc:
        response = exc
    with response:
        payload = response.read()
        return response.status, json.loads(payload) if payload else {}, response.headers


def expect(actual, wanted):
    if actual != wanted:
        raise AssertionError(f"expected {wanted!r}, received {actual!r}")


def ready():
    deadline = time.monotonic() + 60
    last = "no published API address"
    while time.monotonic() < deadline:
        mapping = compose("port", "api", "8080", check=False)
        address = mapping.stdout.strip()
        if mapping.returncode == 0 and address.startswith("127.0.0.1:") and address.removeprefix("127.0.0.1:").isdigit():
            base = "http://" + address
            try:
                status = request(base, "GET", "/readyz")[0]
                if status == 204:
                    return base
                last = f"{base}/readyz returned HTTP {status}"
            except (OSError, ValueError) as exc:
                last = f"{base}/readyz: {exc}"
        else:
            last = f"port discovery failed: {mapping.stderr.strip() or address!r}"
        time.sleep(0.5)
    status = compose("ps", "--all", "api", "postgres", check=False)
    logs = compose("logs", "--no-color", "--tail", "30", "api", check=False)
    raise RuntimeError(f"API readiness timed out: {last}\n{status.stdout}\n{logs.stdout}{logs.stderr}")


def exercise_job_notifications(deployment):
    # Use one real PostgreSQL session so the listener is registered before
    # each transaction. This fixture is disposable and has no active workers.
    result = compose(
        "exec", "-T", "postgres", "psql", "-XAt", "-v", "ON_ERROR_STOP=1",
        "-U", "stratos_owner", "-d", "stratos",
        "-c", "LISTEN stratos_build_jobs",
        "-c", "LISTEN stratos_runtime_jobs",
        "-c", f"BEGIN; INSERT INTO deployment_jobs(deployment_id,stage) "
              f"VALUES('{deployment}','runtime'); ROLLBACK",
        "-c", f"BEGIN; DELETE FROM deployment_jobs WHERE deployment_id='{deployment}' AND stage='build'; "
              f"INSERT INTO deployment_jobs(deployment_id,stage) VALUES('{deployment}','build'); COMMIT",
        "-c", f"BEGIN; INSERT INTO deployment_jobs(deployment_id,stage) "
              f"VALUES('{deployment}','runtime'); COMMIT",
        "-c", f"DELETE FROM deployment_jobs WHERE deployment_id='{deployment}' AND stage='runtime'",
    )
    notifications = [line for line in result.stdout.splitlines()
                     if line.startswith("Asynchronous notification ")]
    expect(len(notifications), 2)
    for line, stage in zip(notifications, ("build", "runtime")):
        expect(bool(re.fullmatch(f'Asynchronous notification "stratos_{stage}_jobs" '
                                 r'received from server process with PID \d+\.', line)), True)
    print("PASS transaction-bound, payload-free build and runtime wake-ups", flush=True)


def exercise_worker_wake(deployment):
    password = secrets.token_hex(24)
    sql(f"CREATE ROLE acceptance_listener LOGIN IN ROLE stratos_executor PASSWORD '{password}'")
    image = "stratos-worker-listener:" + PROJECT
    built = subprocess.run(["docker", "build", "-f", "tests/worker_listener.Dockerfile", "-t", image, "."],
                           cwd=ROOT, capture_output=True, text=True, timeout=900)
    if built.returncode:
        raise AssertionError("worker listener fixture build failed: " + built.stderr[-2000:])
    container = "stratos-worker-listener-" + PROJECT
    with tempfile.TemporaryDirectory(prefix="stratos-worker-listener-") as folder:
        state = Path(folder) / "events.json"
        environment = {**os.environ, "PGHOST": "postgres", "PGPORT": "5432", "PGDATABASE": "stratos",
                       "PGUSER": "acceptance_listener", "PGPASSWORD": password}
        subprocess.run(["docker", "run", "--detach", "--network", PROJECT + "_control",
                        "--volume", f"{folder}:/state", "--env", "PGHOST", "--env", "PGPORT",
                        "--env", "PGDATABASE", "--env", "PGUSER", "--env", "PGPASSWORD",
                        "--name", container, image], cwd=ROOT, env=environment, check=True,
                       capture_output=True, text=True, timeout=60)
        try:
            def status():
                try:
                    return json.loads(state.read_text())
                except (FileNotFoundError, json.JSONDecodeError):
                    return {"listens": 0, "notifications": []}

            def wait_until(predicate, label, timeout=20):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    observed = status()
                    if predicate(observed):
                        return observed
                    time.sleep(0.2)
                raise AssertionError("worker listener did not " + label + ": " + str(status()))

            wait_until(lambda result: result["listens"] >= 1, "register LISTEN")
            sql(f"INSERT INTO deployment_jobs(deployment_id,stage) VALUES('{deployment}','runtime')")
            wait_until(lambda result: len(result["notifications"]) >= 1, "receive initial notification")
            sql(f"DELETE FROM deployment_jobs WHERE deployment_id='{deployment}' AND stage='runtime'")
            compose("restart", "postgres")
            wait_until(lambda result: result["listens"] >= 2, "reconnect after PostgreSQL restart", timeout=30)
            sql(f"INSERT INTO deployment_jobs(deployment_id,stage) VALUES('{deployment}','runtime')")
            result = wait_until(lambda observed: len(observed["notifications"]) >= 2,
                                "receive notification after reconnect")
            expect(result["notifications"], [{"channel": "stratos_runtime_jobs", "payload": ""},
                                              {"channel": "stratos_runtime_jobs", "payload": ""}])
            sql(f"DELETE FROM deployment_jobs WHERE deployment_id='{deployment}' AND stage='runtime'")
            report = ROOT / ".stratos-results" / ("worker-db-reconnect-" + PROJECT + ".json")
            write_result_json(report, {"result": "passed", "postgres_restarts": 1,
                "listen_registrations": result["listens"], "notifications": result["notifications"]})
            print("PASS runtime worker listener recovered from PostgreSQL restart and received a new wake-up",
                  flush=True)
        finally:
            subprocess.run(["docker", "rm", "-f", container], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def exercise_deployments(base, path, editor, viewer, other):
    # Queue-protocol fault test only. No external source, registry or runtime is contacted.
    sha = "1" * 40
    key = str(uuid4())
    def submit(token, commit=sha, request_key=key):
        return request(base,"POST",path+"/deploy",token,{"commit":commit},key=request_key)

    expect(submit(editor)[0],403)
    expect(submit(viewer)[0],403)
    expect(submit(other)[0],404)
    compose("run","--rm","-T","--no-deps","operator","approve-source","alpha","example","example/fixture",sha)
    expect(request(base,"POST",path+"/deploy",editor,{"commit":sha})[0],400)
    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(lambda _: submit(editor), range(2)))
    expect([row[0] for row in responses],[202,202])
    deployment = responses[0][1]["id"]
    expect(responses[1][1]["id"],deployment)
    expect(responses[0][1]["state"],"QUEUED")
    expect(submit(editor,"2"*40)[0],409)
    inspect = responses[0][2]["Location"]
    expect(request(base,"GET",inspect,other)[0],404)
    events = request(base,"GET",inspect+"/events",viewer)[1]
    expect(len(events),1)
    cursor = str(events[0]["sequence"])
    expect(request(base,"GET",inspect+"/events?after="+cursor,viewer)[1],[])
    expect(sql("SELECT count(*) FROM deployment_jobs"),"1")
    expect(sql("SELECT has_function_privilege('stratos_app','claim_deployment_job(text,uuid,integer,integer)','EXECUTE')"),"f")
    exercise_job_notifications(deployment)
    if WORKER_WAKE:
        exercise_worker_wake(deployment)

    sql("CREATE ROLE acceptance_builder LOGIN IN ROLE stratos_builder")
    def claim():
        return json.loads(sql("SELECT claim_deployment_job('build',NULL,NULL,NULL)::text","acceptance_builder"))
    first = claim()
    expect(first["id"],deployment)
    compose("restart","api")
    base = ready()
    expect(request(base,"GET",inspect,viewer)[1]["state"],"FETCHING_SOURCE")
    # Only the disposable owner changes time here to exercise redelivery.
    sql(f"UPDATE deployment_jobs SET lease_until=now()-interval '1 second' WHERE deployment_id='{deployment}'")
    second = claim()
    if second["lease"] == first["lease"]:
        raise AssertionError("redelivery reused the obsolete fence")
    def record(job,state):
        return sql(f"SELECT record_deployment_step('{deployment}','build','{job['lease']}','{state}','simulated worker step',NULL)","acceptance_builder")
    expect(record(first,"BUILDING"),"f")
    expect(record(second,"BUILDING"),"t")
    expect(submit(editor,request_key=str(uuid4()))[0],202)
    expect(record(second,"SCANNING"),"f")
    expect(request(base,"GET",inspect,viewer)[1]["state"],"SUPERSEDED")
    status, history, _ = request(base, "GET", path + "/deployments", viewer)
    expect(status, 200)
    expect([release["state"] for release in history], ["QUEUED", "SUPERSEDED"])
    print("PASS approved source, idempotency, event replay, durable delivery and stale-worker fencing",flush=True)
    return base



def exercise_route_state(base, editor, viewer, other):
    # The database is disposable. Drive admission through the API and stand in
    # for verified runtime results so the check needs no Git or OCI credentials.
    collection = "/api/v1/projects"
    status, project, _ = request(base, "POST", collection, editor,
                                 {"slug": "routes", "spec": SPEC})
    expect(status, 201)
    project_id = project["id"]
    path = f"{collection}/{project_id}"
    commit = "2" * 40
    node = str(uuid4())
    login = "acceptance_executor"
    compose("run", "--rm", "-T", "--no-deps", "operator", "approve-source",
            "alpha", "routes", "example/fixture", commit)
    sql(f"""
        CREATE ROLE {login} LOGIN IN ROLE stratos_executor;
        INSERT INTO execution_nodes(id,login_name,cpu_millis,memory_mib)
            VALUES('{node}','{login}',3000,4096);
        INSERT INTO private_project_routes(tenant_id,project_id,node_id,hostname)
            SELECT tenant_id,id,'{node}','routes.stratos.test' FROM projects WHERE id='{project_id}';
    """)
    expect(sql("SELECT has_function_privilege('stratos_app',"
               "'read_private_route_targets(uuid)','EXECUTE')"), "f")
    expect(sql(f"SELECT read_private_route_targets('{uuid4()}')", login), "[]")

    def deploy(canary=None):
        status, deployment, _ = request(base, "POST", path + "/deploy", editor,
                                        {"commit": commit, **({"canary": canary} if canary else {})},
                                        key=str(uuid4()))
        expect(status, 202)
        return deployment["id"]

    def mark_ready(deployment, port):
        endpoints = json.dumps([{"port": port}])
        sql(f"""
            UPDATE deployments SET state='READY',endpoints='{endpoints}'
                WHERE id='{deployment}';
            INSERT INTO node_reservations(deployment_id,node_id,cpu_millis,memory_mib)
                VALUES('{deployment}','{node}',250,128);
        """)

    def target():
        return json.loads(sql(f"SELECT read_private_route_targets('{node}')", login))[0]["deployment"]

    def confirm(deployment):
        return sql(f"SELECT confirm_private_route('{node}','{project_id}','{deployment}')", login)

    def cleanup():
        data = sql(f"SELECT claim_deployment_cleanup('{node}')", login)
        return json.loads(data) if data else None

    first = deploy()
    mark_ready(first, 18081)
    expect(target(), first)
    expect(confirm(first), "t")
    second = deploy()
    expect(target(), first)
    expect(confirm(first), "f")
    mark_ready(second, 18082)
    expect(target(), second)
    expect(cleanup(), None)
    expect(confirm(second), "t")
    expect(cleanup(), None)
    third = deploy()
    mark_ready(third, 18083)
    expect(cleanup(), None)
    expect(confirm(third), "t")
    retired = cleanup()
    expect(retired["id"], first)
    expect(sql(f"SELECT finish_deployment_cleanup('{first}','{retired['token']}')", login), "t")

    stale = compose("run", "--rm", "-T", "--no-deps", "operator",
                    "rollback-route", project_id, second, check=False)
    if stale.returncode == 0:
        raise AssertionError("rollback accepted an obsolete active release")
    result = compose("run", "--rm", "-T", "--no-deps", "operator",
                     "rollback-route", project_id, third)
    expect(result.stdout.strip(), second)
    expect(target(), second)
    expect(confirm(third), "f")
    expect(cleanup(), None)
    expect(confirm(second), "t")
    expect(cleanup(), None)
    print("PASS route migration, node scoping, drain-gated cleanup and operator rollback", flush=True)

    rolling = {"max_surge": 1, "max_unavailable": 0, "min_ready_seconds": 2,
               "timeout_seconds": 120, "drain_grace_seconds": 1}
    body = {"commit": commit, "rolling": rolling}
    rolling_key = str(uuid4())
    before = sql(f"SELECT count(*) FROM deployments WHERE project_id='{project_id}'")
    expect(request(base, "POST", path + "/deploy", editor, body, key=rolling_key)[0], 409)
    expect(sql(f"SELECT count(*) FROM deployments WHERE project_id='{project_id}'"), before)
    expect(sql("SELECT has_column_privilege('stratos_app','execution_nodes','rolling_ready','UPDATE')"), "f")

    # Enable admission only inside the disposable database to test persistence
    # and replay. The fixture does not run a legacy executor on this queued job.
    sql(f"UPDATE execution_nodes SET rolling_ready=true WHERE id='{node}'")
    bad = {"commit": commit, "rolling": {**rolling, "max_surge": 0}}
    expect(request(base, "POST", path + "/deploy", editor, bad, key=rolling_key)[0], 422)
    status, accepted, headers = request(base, "POST", path + "/deploy", editor, body, key=rolling_key)
    expect(status, 202)
    expect(accepted["rolling"], rolling)
    replay_status, replay, _ = request(base, "POST", path + "/deploy", editor, body, key=rolling_key)
    expect((replay_status, replay["id"], replay["rolling"]), (202, accepted["id"], rolling))
    expect(request(base, "GET", headers["Location"], editor)[1]["rolling"], rolling)
    different = {"commit": commit, "rolling": {**rolling, "min_ready_seconds": 3}}
    expect(request(base, "POST", path + "/deploy", editor, different, key=rolling_key)[0], 409)
    expect(request(base, "POST", path + "/deploy", editor,
                   {"commit": commit}, key=str(uuid4()))[0], 409)
    admitted = accepted["id"]
    expect(sql(f"SELECT base_deployment_id FROM rolling_release_requests WHERE deployment_id='{admitted}'"), second)
    expect(sql(f"SELECT count(*) FROM deployment_jobs WHERE deployment_id='{admitted}'"), "1")
    print("PASS rolling API capability gate, durable admission and idempotent replay", flush=True)

    # Only this disposable database injects completion of the build stage.
    image = "127.0.0.1:5443/stratos/fixture@sha256:" + "b" * 64
    sql(f"""
        UPDATE deployments SET image_ref='{image}' WHERE id IN ('{second}','{admitted}');
        UPDATE deployments SET state='IMAGE_PUBLISHED' WHERE id='{admitted}';
        UPDATE deployment_jobs SET status='done' WHERE deployment_id='{admitted}' AND stage='build';
        INSERT INTO deployment_jobs(deployment_id,stage) VALUES('{admitted}','runtime');
    """)
    expect(sql("SELECT has_function_privilege('stratos_app',"
               "'claim_rolling_deployment_job(uuid,integer,integer)','EXECUTE')"), "f")
    expect(sql("SELECT has_function_privilege('stratos_app',"
               "'report_execution_node(uuid,integer,integer)','EXECUTE') OR "
               "has_column_privilege('stratos_executor','execution_nodes','draining','UPDATE')"), "f")
    expect(sql(f"SELECT report_execution_node('{uuid4()}',4000,8192)", login), "f")
    expect(sql(f"SELECT report_execution_node('{node}',1000,8192)", login), "f")
    rolling_claim = f"SELECT claim_rolling_deployment_job('{node}',4000,8192)"
    expect(sql(rolling_claim, login), "")
    report = f"SELECT report_execution_node('{node}',4000,8192)"
    expect(sql(report, login), "t")
    sql(f"UPDATE execution_nodes SET last_heartbeat_at=now()-interval '31 seconds' WHERE id='{node}'")
    expect(sql(rolling_claim, login), "")
    expect(sql(report, login), "t")
    sql(f"UPDATE execution_nodes SET draining=true WHERE id='{node}'")
    expect(sql(rolling_claim, login), "")
    sql(f"UPDATE execution_nodes SET draining=false WHERE id='{node}'")
    expect(sql(report, login), "t")
    print("PASS runtime heartbeat identity, expiry and placement drain", flush=True)
    expect(sql(f"SELECT claim_deployment_job('runtime','{node}',4000,8192)", login), "")
    first_lease = json.loads(sql(rolling_claim, login))
    expect(first_lease["id"], admitted)
    expect(first_lease["rolling"]["base"]["id"], second)
    expect(first_lease["rolling"]["policy"], rolling)
    expect(sql(f"SELECT claim_rolling_deployment_job('{node}',4000,8192)", login), "")
    sql(f"UPDATE deployment_jobs SET lease_until=now()-interval '1 second' "
        f"WHERE deployment_id='{admitted}' AND stage='runtime'")
    sql(f"UPDATE execution_nodes SET draining=true WHERE id='{node}'")
    expect(sql(report, login), "t")
    fresh = json.loads(sql(rolling_claim, login))
    if first_lease["lease"] == fresh["lease"]:
        raise AssertionError("rolling claim reused an expired lease")
    expect(sql(f"SELECT record_deployment_step('{admitted}','runtime','{first_lease['lease']}',"
               "'STARTING','obsolete rolling worker',NULL)", login), "f")
    expect(sql(f"SELECT record_deployment_step('{admitted}','runtime','{fresh['lease']}',"
               "'STARTING','qualified rolling worker',NULL)", login), "t")
    print("PASS rolling worker lease isolation and restart fencing", flush=True)

    expect(sql(f"SELECT rolling_snapshot_held('{node}')", login), "t")
    expect(sql(f"SELECT record_deployment_step('{admitted}','runtime','{fresh['lease']}',"
               "'VERIFYING','candidate ports ready',NULL)", login), "t")
    endpoints = json.dumps([{"port": 18084}])
    expect(sql(f"SELECT finish_rolling_deployment('{admitted}','{first_lease['lease']}',"
               f"'{endpoints}'::jsonb)", login), "f")
    expect(sql(f"SELECT active_deployment_id FROM private_project_routes WHERE project_id='{project_id}'"), second)
    expect(sql(f"SELECT finish_rolling_deployment('{admitted}','{fresh['lease']}',"
               f"'{endpoints}'::jsonb)", login), "t")
    expect(sql(f"SELECT active_deployment_id FROM private_project_routes WHERE project_id='{project_id}'"), admitted)
    expect(sql(f"SELECT state FROM deployments WHERE id='{second}'"), "SUPERSEDED")
    expect(sql(f"SELECT rolling_snapshot_held('{node}')", login), "f")
    expect(request(base, "GET", headers["Location"], editor)[1]["state"], "READY")
    print("PASS rolling completion atomically activates the route and retires the base", flush=True)

    exercise_canary_http(base, editor, viewer, deploy, mark_ready, target, project_id, node, login,
                         admitted, other, publisher_host="routes.stratos.test")


def exercise_canary_http(base, editor, viewer, deploy, mark_ready, target, project_id, node, login,
                         admitted, other, publisher_host):
    import json
    import time
    from pathlib import Path
    from urllib.error import HTTPError
    from urllib.request import Request, urlopen
    from stratos_worker.route_publication import read_publication_metrics

    def worker_query(statement, params):
        if "read_private_route_targets" in statement:
            return json.loads(sql(f"SELECT read_private_route_targets('{node}')", login))
        if "read_canary_rollouts" in statement:
            return json.loads(sql(f"SELECT read_canary_rollouts('{node}')", login))
        query = statement
        for value in params:
            encoded = str(value) if isinstance(value, int) else "'" + str(value).replace("'", "''") + "'"
            query = query.replace("%s", encoded, 1)
        return sql(query, login)

    def rollout(deployment):
        raw = sql(f"SELECT jsonb_build_object('stage',stage,'publication',publication) "
                  f"FROM canary_rollouts WHERE deployment_id='{deployment}'")
        return json.loads(raw) if raw else None

    def wait_ack(controller, deployment=None, timeout=20):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            controller.reconcile(worker_query, node)
            snapshot = controller.snapshot
            if snapshot and controller.has_acknowledgement(snapshot):
                if deployment is None:
                    return snapshot
                current = rollout(deployment)
                if current and current["publication"] == snapshot["publication"]:
                    return snapshot
            time.sleep(0.25)
        raise AssertionError("router did not acknowledge the current canary publication")

    def call_router(router_url):
        request = Request(router_url, headers={"Host": publisher_host})
        try:
            with urlopen(request, timeout=4) as response:
                return response.status, json.loads(response.read())
        except HTTPError as error:
            return error.code, json.loads(error.read())

    def pump(controller, router_url, deployment, wanted_stage, bad_candidate=False, timeout=35):
        deadline = time.monotonic() + timeout
        pub = wait_ack(controller, deployment)
        original = rollout(deployment)
        stage = original["stage"]
        while time.monotonic() < deadline:
            errors = 0
            identities = set()
            for _ in range(320):
                status, body = call_router(router_url)
                identities.add(body.get("identity"))
                if status >= 500:
                    errors += 1
                elif status != 200:
                    raise AssertionError(f"router returned unexpected HTTP {status}")
            time.sleep(1.15)
            controller.reconcile(worker_query, node)
            current = rollout(deployment)
            if current is None:
                return {"stage": stage, "http_5xx": errors, "identities": sorted(identities),
                        "publication": pub["publication"], "decision": "finished"}
            if current["stage"] != stage:
                stale = worker_query(
                    "SELECT analyze_canary_publication(%s,%s::smallint,%s,%s,%s,%s,%s)",
                    (deployment, stage, pub["publication"], 100, 0, 100, 0))
                expect(stale, "stale")
                return {"stage": stage, "http_5xx": errors, "identities": sorted(identities),
                        "publication": pub["publication"], "decision": "advance"}
            if current["publication"] != pub["publication"]:
                pub = wait_ack(controller, deployment)
                stage = current["stage"]
                continue
        raise AssertionError(f"canary stage {stage} did not make a decision")

    image = "stratos-canary-router:" + PROJECT
    subprocess.run(["docker", "build", "-f", "tests/canary-router.Dockerfile", "-t", image, "."],
                   cwd=ROOT, check=True, timeout=900)
    container = "stratos-canary-router-" + PROJECT
    with tempfile.TemporaryDirectory(prefix="stratos-canary-") as folder:
        state = Path(folder)
        route_file = state / "routes.json"
        ack_file = state / "ack.json"
        metrics_file = state / "metrics.json"
        sql(f"UPDATE deployments SET endpoints='[{{\"port\":18081}}]'::jsonb WHERE id='{admitted}'")
        controller = RoutePublisher(route_file, ack_file, publisher_host, metrics_file)
        controller.reconcile(worker_query, node)
        network = PROJECT + "_control"
        subprocess.run(["docker", "run", "--detach", "--network", network,
                        "--user", f"{os.getuid()}:{os.getgid()}",
                        "--publish", "127.0.0.1::18079/tcp", "--volume", f"{folder}:/state",
                        "--name", container, image], cwd=ROOT, check=True, capture_output=True,
                        text=True, timeout=60)
        try:
            mapped = subprocess.run(["docker", "port", container, "18079/tcp"], check=True,
                                    capture_output=True, text=True).stdout.strip().split(":")[-1]
            router_url = "http://127.0.0.1:" + mapped + "/"
            first_ack = wait_ack(controller)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                status, body = call_router(router_url)
                if status == 200 and body.get("identity") == "baseline":
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("baseline did not serve real HTTP before canary admission")

            policy = {"baseline_weight": 90, "candidate_weight": 10,
                      "sample_size": 10, "max_error_rate": 0.05}
            candidate = deploy(policy)
            expect(sql(f"SELECT baseline_id FROM canary_rollouts WHERE deployment_id='{candidate}'"), admitted)
            mark_ready(candidate, 18082)
            expect(target(), admitted)
            controller.reconcile(worker_query, node)
            published = wait_ack(controller, candidate)
            expect(sql(f"SELECT confirm_private_route('{node}','{project_id}','{candidate}')", login), "f")

            # Accumulate enough telemetry to decide, but leave the worker paused.
            # Restart must fence this unconsumed sample to the old publication.
            old_publication = published["publication"]
            for _ in range(320):
                call_router(router_url)
            deadline = time.monotonic() + 10
            old_sample = None
            while time.monotonic() < deadline:
                old_sample = read_publication_metrics(metrics_file, route_file, ack_file,
                    old_publication, [{"port": 18081}], [{"port": 18082}])
                if old_sample and old_sample["baseline_requests"] >= policy["sample_size"] \
                        and old_sample["candidate_requests"] >= policy["sample_size"]:
                    break
                time.sleep(0.2)
            else:
                raise AssertionError(f"pre-restart telemetry did not reach the sample threshold: {old_sample}")
            restarted = RoutePublisher(route_file, ack_file, publisher_host, metrics_file)
            restarted.reconcile(worker_query, node)
            new_publication = wait_ack(restarted, candidate)["publication"]
            if new_publication == old_publication:
                raise AssertionError("controller restart reused a canary publication ID")
            expect(rollout(candidate)["stage"], 1)
            CANARY_EVIDENCE["restart"] = {"old_publication": old_publication,
                                           "new_publication": new_publication,
                                           "stage_preserved": 1,
                                           "stale_sample_rejected": old_sample}
            controller = restarted

            healthy_stages = []
            for wanted in (2, 3, 4):
                result = pump(controller, router_url, candidate, wanted)
                if result["decision"] != "advance" or result["http_5xx"]:
                    raise AssertionError(f"healthy canary failed stage {result}")
                healthy_stages.append(result)
                if wanted < 4:
                    deadline = time.monotonic() + 20
                    while time.monotonic() < deadline:
                        controller.reconcile(worker_query, node)
                        current = rollout(candidate)
                        if current and current["stage"] == wanted:
                            break
                        time.sleep(0.25)
                    else:
                        raise AssertionError("next healthy canary stage was not admitted")
                    wait_ack(controller, candidate)
            final = pump(controller, router_url, candidate, None)
            if final["decision"] != "finished":
                raise AssertionError("healthy candidate did not promote to full traffic")
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                controller.reconcile(worker_query, node)
                if controller.snapshot and all(endpoint["port"] == 18082
                                                for route in controller.snapshot["routes"]
                                                for endpoint in route["endpoints"]):
                    if controller.has_acknowledgement(controller.snapshot):
                        break
                time.sleep(0.25)
            else:
                raise AssertionError("full-traffic candidate route was not acknowledged")
            promoted_identity = {call_router(router_url)[1]["identity"] for _ in range(25)}
            expect(promoted_identity, {"candidate"})
            expect(sql(f"SELECT active_deployment_id FROM private_project_routes WHERE project_id='{project_id}'"),
                   candidate)
            CANARY_EVIDENCE["healthy"] = {"stages": healthy_stages, "promoted_http_identity": "candidate"}

            rejected = deploy(policy)
            expect(sql(f"SELECT baseline_id FROM canary_rollouts WHERE deployment_id='{rejected}'"), candidate)
            mark_ready(rejected, 18083)
            controller.reconcile(worker_query, node)
            wait_ack(controller, rejected)
            failure = pump(controller, router_url, rejected, None, bad_candidate=True)
            if failure["decision"] != "finished" or failure["http_5xx"] == 0:
                raise AssertionError(f"unhealthy candidate did not produce measured failures: {failure}")
            expect(sql(f"SELECT state FROM deployments WHERE id='{rejected}'"), "FAILED")
            expect(sql(f"SELECT deployment_id FROM deployment_heads WHERE project_id='{project_id}'"), candidate)
            expect(sql(f"SELECT active_deployment_id FROM private_project_routes WHERE project_id='{project_id}'"),
                   candidate)
            incidents = request(base, "GET", f"/api/v1/projects/{project_id}/incidents", editor)[1]
            matched = [item for item in incidents if item["deployment_id"] == rejected]
            expect(len(matched), 1)
            expect(matched[0]["category"], "canary_rollback")
            expect(matched[0]["status"], "open")
            denied = request(base, "GET", f"/api/v1/projects/{project_id}/incidents", other)[0]
            expect(denied, 404)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                controller.reconcile(worker_query, node)
                if controller.snapshot and [entry["port"] for route in controller.snapshot["routes"]
                                            for entry in route["endpoints"]] == [18082]:
                    if controller.has_acknowledgement(controller.snapshot):
                        break
                time.sleep(0.25)
            else:
                raise AssertionError("rollback did not restore acknowledged baseline-only route")
            restored = [call_router(router_url) for _ in range(25)]
            expect({body["identity"] for status, body in restored if status == 200}, {"candidate"})
            expect(sum(status >= 500 for status, _ in restored), 0)
            CANARY_EVIDENCE["rollback"] = {"http_5xx_during_candidate": failure["http_5xx"],
                                            "restored_identity": "candidate",
                                            "restored_http_5xx": 0,
                                            "incident": matched[0],
                                            "cross_tenant_status": denied}
            print("PASS real HTTP canary weighting, restart fencing, healthy promotion and rollback", flush=True)
        finally:
            subprocess.run(["docker", "rm", "-f", container], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    report = ROOT / ".stratos-results" / ("canary-http-" + PROJECT + ".json")
    CANARY_EVIDENCE["report"] = str(report.relative_to(ROOT))
    write_result_json(report, {"command": "make verify / tests/acceptance.py",
                               "result": "passed", "evidence": CANARY_EVIDENCE})

    exercise_crash_loop(base, editor, viewer, other, deploy, mark_ready, project_id, node, login)


def exercise_crash_loop(base, editor, viewer, other, deploy, mark_ready, project_id, node, login):
    from stratos_worker.runtime import Engine, reconcile_exits

    def worker_query(statement, params):
        if "read_private_route_targets" in statement:
            return json.loads(sql(f"SELECT read_private_route_targets('{node}')", login))
        if "read_canary_rollouts" in statement:
            return json.loads(sql(f"SELECT read_canary_rollouts('{node}')", login))
        query = statement
        for value in params:
            encoded = str(value) if isinstance(value, int) else "'" + str(value).replace("'", "''") + "'"
            query = query.replace("%s", encoded, 1)
        raw = sql(query, login)
        if raw == "t":
            return True
        if raw == "f":
            return False
        return raw

    sample_image = "stratos-crashloop-sample:" + PROJECT
    router_image = "stratos-canary-router:" + PROJECT
    subprocess.run(["docker", "build", "-t", sample_image, "sample-apps/http"],
                   cwd=ROOT, check=True, capture_output=True, text=True, timeout=900)
    blue = sql(f"SELECT active_deployment_id FROM private_project_routes WHERE project_id='{project_id}'")

    router_container = "stratos-crashloop-router-" + PROJECT
    blue_container = f"stratos-{blue}-0"

    class LocalDockerEngine(Engine):
        def __init__(self):
            self.command = ["docker"]

    engine = LocalDockerEngine()
    green_container = None
    with tempfile.TemporaryDirectory(prefix="stratos-crashloop-") as folder:
        state = Path(folder)
        route_file = state / "routes.json"
        ack_file = state / "ack.json"
        controller = RoutePublisher(route_file, ack_file, "routes.stratos.test")
        # Initial snapshot uses blue's existing port 18082 served by canary_router_fixture.
        controller.reconcile(worker_query, node)
        subprocess.run(["docker", "run", "--detach", "--network", PROJECT + "_control",
                        "--user", f"{os.getuid()}:{os.getgid()}",
                        "--publish", "127.0.0.1::18079/tcp", "--volume", f"{folder}:/state",
                        "--name", router_container, router_image],
                       cwd=ROOT, check=True, capture_output=True, text=True, timeout=60)
        try:
            mapped = subprocess.run(["docker", "port", router_container, "18079/tcp"], check=True,
                                    capture_output=True, text=True).stdout.strip().split(":")[-1]
            router_url = f"http://127.0.0.1:{mapped}"

            def call(method, path):
                req = Request(router_url + path, headers={"Host": "routes.stratos.test"}, method=method)
                try:
                    with urlopen(req, timeout=4) as resp:
                        return resp.status, json.loads(resp.read())
                except HTTPError as err:
                    raw = err.read()
                    try:
                        return err.code, json.loads(raw) if raw else {}
                    except ValueError:
                        return err.code, {}

            green = deploy()
            green_container = f"stratos-{green}-0"
            subprocess.run([
                "docker", "run", "--detach", "--network", f"container:{router_container}",
                "--name", blue_container, "-e", "APP_VERSION=blue-stable",
                "--label", "stratos.managed=true", "--label", f"stratos.deployment={blue}",
                "--label", "stratos.replica=0",
                sample_image, "--mode", "healthy", "--listen", "127.0.0.1", "--port", "18091",
            ], cwd=ROOT, check=True, capture_output=True, text=True, timeout=60)
            subprocess.run([
                "docker", "run", "--detach", "--network", f"container:{router_container}",
                "--name", green_container, "-e", "APP_VERSION=green-crashy",
                "--label", "stratos.managed=true", "--label", f"stratos.deployment={green}",
                "--label", "stratos.replica=0",
                sample_image, "--mode", "healthy", "--enable-dev-chaos",
                "--listen", "127.0.0.1", "--port", "18092",
            ], cwd=ROOT, check=True, capture_output=True, text=True, timeout=60)
            sql(f"UPDATE deployments SET endpoints='[{{\"port\":18091}}]'::jsonb WHERE id='{blue}'")
            mark_ready(green, 18092)

            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                controller.reconcile(worker_query, node)
                if sql(f"SELECT active_deployment_id FROM private_project_routes WHERE project_id='{project_id}'") == green:
                    status, body = call("GET", "/version")
                    if status == 200 and body.get("version") == "green-crashy":
                        break
                time.sleep(0.25)
            else:
                raise AssertionError("green release did not serve live traffic before crash injection")

            for restart_num in range(1, 4):
                call("POST", "/dev/crash")
                wait_exit = time.monotonic() + 10
                while time.monotonic() < wait_exit:
                    if not engine.inspect("container", green_container)["State"]["Running"]:
                        break
                    time.sleep(0.1)
                else:
                    raise AssertionError(f"green container did not exit on crash {restart_num}")
                outcomes = reconcile_exits(engine, worker_query, node)
                expect(outcomes, ["restarted"])
                # Duplicate exit observation must be idempotent without spending extra budget.
                expect(reconcile_exits(engine, worker_query, node), [])
                wait_up = time.monotonic() + 10
                while time.monotonic() < wait_up:
                    status, body = call("GET", "/version")
                    if status == 200 and body.get("version") == "green-crashy":
                        break
                    time.sleep(0.2)
                else:
                    raise AssertionError(f"green container did not recover on restart {restart_num}")

            # 4th crash exhausts the 3-restart budget and triggers automatic rollback to blue.
            call("POST", "/dev/crash")
            wait_exit = time.monotonic() + 10
            while time.monotonic() < wait_exit:
                if not engine.inspect("container", green_container)["State"]["Running"]:
                    break
                time.sleep(0.1)
            expect(reconcile_exits(engine, worker_query, node), ["rollback"])
            expect(reconcile_exits(engine, worker_query, node), ["rollback"])
            expect(sql(f"SELECT state FROM deployments WHERE id='{green}'"), "FAILED")
            expect(sql(f"SELECT deployment_id FROM deployment_heads WHERE project_id='{project_id}'"), blue)

            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                controller.reconcile(worker_query, node)
                if sql(f"SELECT active_deployment_id FROM private_project_routes WHERE project_id='{project_id}'") == blue:
                    status, body = call("GET", "/version")
                    if status == 200 and body.get("version") == "blue-stable":
                        break
                time.sleep(0.25)
            else:
                raise AssertionError("crash-loop rollback did not restore live traffic to blue")

            incidents = request(base, "GET", f"/api/v1/projects/{project_id}/incidents", editor)[1]
            crash_incidents = [item for item in incidents if item["deployment_id"] == green and item["category"] == "crash_loop"]
            expect(len(crash_incidents), 1)
            expect(crash_incidents[0]["status"], "open")
            expect(crash_incidents[0]["resolved_at"], None)
            incident_id = crash_incidents[0]["id"]
            expect(request(base, "GET", f"/api/v1/projects/{project_id}/incidents", other)[0], 404)
            expect(request(base, "POST", f"/api/v1/projects/{project_id}/incidents/{incident_id}/resolve", viewer)[0], 403)
            res_status, resolved, _ = request(base, "POST", f"/api/v1/projects/{project_id}/incidents/{incident_id}/resolve", editor)
            expect(res_status, 200)
            expect(resolved["status"], "resolved")
            expect(resolved["resolved_at"] is not None, True)
            print("PASS active-release crash-loop bounded restarts, automatic rollback, traffic recovery and incident lifecycle", flush=True)
        finally:
            for name in (green_container, blue_container, router_container):
                if name:
                    subprocess.run(["docker", "rm", "-f", name], check=False,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def exercise_node_placement(base, editor, other):
    nodes = [(str(uuid4()), "acceptance_node_a"), (str(uuid4()), "acceptance_node_b")]
    for node, login in nodes:
        sql(f"""
            CREATE ROLE {login} LOGIN IN ROLE stratos_executor;
            INSERT INTO execution_nodes(id,login_name,cpu_millis,memory_mib)
                VALUES('{node}','{login}',250,128);
        """)
        expect(sql(f"SELECT report_execution_node('{node}',250,128)", login), "t")
    expect(sql(f"SELECT report_execution_node('{nodes[1][0]}',250,128)", nodes[0][1]), "f")

    def pending(slug):
        status, project, _ = request(base, "POST", "/api/v1/projects", editor, {"slug": slug, "spec": SPEC})
        expect(status, 201)
        commit = "3" * 40
        compose("run", "--rm", "-T", "--no-deps", "operator", "approve-source",
                "alpha", slug, "example/fixture", commit)
        path = f"/api/v1/projects/{project['id']}/deploy"
        status, deployment, _ = request(base, "POST", path, editor, {"commit": commit}, key=str(uuid4()))
        expect(status, 202)
        deployment_id = deployment["id"]
        image = "127.0.0.1:5443/stratos/fixture@sha256:" + "c" * 64
        sql(f"""
            UPDATE deployments SET state='IMAGE_PUBLISHED',image_ref='{image}' WHERE id='{deployment_id}';
            UPDATE deployment_jobs SET status='done' WHERE deployment_id='{deployment_id}' AND stage='build';
            INSERT INTO deployment_jobs(deployment_id,stage) VALUES('{deployment_id}','runtime');
        """)
        return deployment_id

    def claim(identity, cpu=250, memory=128):
        node, login = identity
        expect(sql(f"SELECT report_execution_node('{node}',{cpu},{memory})", login), "t")
        return sql(f"SELECT claim_deployment_job('runtime','{node}',{cpu},{memory})", login)

    first = pending("placement-first")
    for node, login in nodes:
        expect(sql(f"SELECT report_execution_node('{node}',250,128)", login), "t")
    preferred = min(nodes)
    expect(sql("SELECT preferred_execution_node(250,128)"), preferred[0])
    with ThreadPoolExecutor(2) as pool:
        claims = [json.loads(value) for value in pool.map(claim, nodes) if value]
    expect([job["id"] for job in claims], [first])
    winner = sql(f"SELECT node_id FROM node_reservations WHERE deployment_id='{first}'")
    full = next(identity for identity in nodes if identity[0] == winner)
    free = next(identity for identity in nodes if identity[0] != winner)
    second = pending("placement-second")
    expect(claim(full), "")
    expect(json.loads(claim(free))["id"], second)
    expect(sql(f"SELECT node_id FROM node_reservations WHERE deployment_id='{second}'"), free[0])
    print("PASS concurrent node claims reserve capacity once and place on an eligible node", flush=True)

    for identity, capacity in ((full, 1000), (free, 500)):
        node, login = identity
        sql(f"UPDATE execution_nodes SET cpu_millis={capacity},memory_mib={capacity} WHERE id='{node}'")
        expect(sql(f"SELECT report_execution_node('{node}',1000,1000)", login), "t")

    preferred_id, _ = full
    fallback_id, fallback_login = free
    third = pending("placement-fallback")
    for node, login in nodes:
        expect(sql(f"SELECT report_execution_node('{node}',1000,1000)", login), "t")
    expect(sql("SELECT preferred_execution_node(250,128)"), preferred_id)
    # Pin the first claim to a fresh creation timestamp without wall-clock sleeps.
    # Force the age boundary with the fixture owner to exercise the fallback.
    nonpreferred_claim = f"claim_deployment_job('runtime','{fallback_id}',1000,1000)"
    fresh_claim = sql(f"BEGIN; UPDATE deployment_jobs SET created_at=clock_timestamp() "
                      f"WHERE deployment_id='{third}' AND stage='runtime'; "
                      f"SET SESSION AUTHORIZATION {fallback_login}; "
                      f"SELECT coalesce({nonpreferred_claim}::text,'deferred'); ROLLBACK")
    expect(fresh_claim.splitlines()[-2], "deferred")
    sql(f"UPDATE deployment_jobs SET created_at=clock_timestamp()-interval '6 seconds' "
        f"WHERE deployment_id='{third}' AND stage='runtime'")
    old_job = json.loads(sql(f"SELECT {nonpreferred_claim}", fallback_login))
    expect(old_job["id"], third)
    print("PASS deterministic capacity ranking and bounded fallback", flush=True)

    requeue = f"SELECT requeue_fenced_runtime_job('{third}','{fallback_id}')"
    sql(f"UPDATE execution_nodes SET enabled=false WHERE id='{fallback_id}'")
    expect(sql(requeue), "f")
    sql(f"UPDATE execution_nodes SET enabled=true WHERE id='{fallback_id}'")
    sql(f"UPDATE execution_nodes SET last_heartbeat_at=now()-interval '31 seconds' WHERE id='{fallback_id}'")
    sql(f"UPDATE deployment_jobs SET lease_until=now()-interval '1 second' "
        f"WHERE deployment_id='{third}' AND stage='runtime'")
    expect(sql(requeue), "f")
    expect(claim(full, 1000, 1000), "")
    expect(sql(f"SELECT node_id FROM node_reservations WHERE deployment_id='{third}'"), fallback_id)
    expect(sql(f"SELECT has_function_privilege('{fallback_login}',"
               "'requeue_fenced_runtime_job(uuid,uuid)','EXECUTE')"), "f")
    expect(sql(f"SELECT record_deployment_step('{third}','runtime','{old_job['lease']}',"
               "'STARTING','stale step',NULL)", fallback_login), "f")
    sql(f"UPDATE execution_nodes SET enabled=false WHERE id='{fallback_id}'")
    expect(sql(requeue), "t")
    expect(sql(requeue), "f")
    replacement = json.loads(claim(full, 1000, 1000))
    expect(replacement["id"], third)
    expect(replacement["image_ref"], old_job["image_ref"])
    expect(replacement["lease"] != old_job["lease"], True)
    expect(sql(f"SELECT node_id FROM node_reservations WHERE deployment_id='{third}'"), preferred_id)
    expect(sql(f"SELECT attempts FROM deployment_jobs WHERE deployment_id='{third}' AND stage='runtime'"), "2")
    expect(sql(f"SELECT count(*) FROM deployment_events WHERE deployment_id='{third}' "
               "AND reason='owner requeued runtime work after fencing its execution node'"), "1")
    print("PASS stale-node reservation holds until owner fencing, then requeues once on another node", flush=True)

    exercise_node_relocation_and_api(base, editor, other, nodes)


def exercise_node_relocation_and_api(base, editor, other, nodes):
    node_dead, login_dead = nodes[1]
    node_live, login_live = nodes[0]
    sql(f"UPDATE execution_nodes SET enabled=true, draining=false, cpu_millis=1000, memory_mib=1024 "
        f"WHERE id IN ('{node_dead}','{node_live}')")
    expect(sql(f"SELECT report_execution_node('{node_dead}',1000,1024)", login_dead), "t")
    expect(sql(f"SELECT report_execution_node('{node_live}',1000,1024)", login_live), "t")

    status, proj, _ = request(base, "POST", "/api/v1/projects", editor, {"slug": "relocatable", "spec": SPEC})
    expect(status, 201)
    pid = proj["id"]
    commit = "4" * 40
    compose("run", "--rm", "-T", "--no-deps", "operator", "approve-source",
            "alpha", "relocatable", "example/fixture", commit)
    _, dep, _ = request(base, "POST", f"/api/v1/projects/{pid}/deploy", editor, {"commit": commit}, key=str(uuid4()))
    did = dep["id"]
    img = "127.0.0.1:5443/stratos/fixture@sha256:" + "d" * 64
    sql(f"""
        INSERT INTO private_project_routes(tenant_id,project_id,node_id,hostname,active_deployment_id)
            SELECT tenant_id,id,'{node_dead}','relocatable.stratos.test','{did}' FROM projects WHERE id='{pid}';
        UPDATE deployments SET state='READY',image_ref='{img}',endpoints='[{{"port":18101}}]'::jsonb WHERE id='{did}';
        INSERT INTO node_reservations(deployment_id,node_id,cpu_millis,memory_mib) VALUES('{did}','{node_dead}',250,128);
        UPDATE deployment_jobs SET status='done' WHERE deployment_id='{did}' AND stage='build';
    """)
    s, topo, _ = request(base, "GET", f"/api/v1/projects/{pid}/topology", editor)
    expect(s, 200)
    expect(topo["node_id"], node_dead)
    expect(request(base, "GET", f"/api/v1/projects/{pid}/topology", other)[0], 404)

    compose("run", "--rm", "-T", "--no-deps", "operator", "drain-node", node_dead, "true")
    nodes_status, nodes_list, _ = request(base, "GET", "/api/v1/nodes", editor)
    expect(nodes_status, 200)
    expect(next(n for n in nodes_list if n["id"] == node_dead)["draining"], True)
    compose("run", "--rm", "-T", "--no-deps", "operator", "enable-node", node_dead, "false")
    relocated = compose("run", "--rm", "-T", "--no-deps", "operator", "relocate-route", pid, node_live)
    expect(relocated.stdout.strip(), did)
    expect(sql(f"SELECT node_id FROM private_project_routes WHERE project_id='{pid}'"), node_live)
    expect(sql(f"SELECT count(*) FROM node_reservations WHERE deployment_id='{did}'"), "0")
    claimed = json.loads(sql(f"SELECT claim_deployment_job('runtime','{node_live}',1000,1024)", login_live))
    expect(claimed["id"], did)
    print("PASS node API, topology, drain/enable controls and routed workload relocation", flush=True)


def exercise_progressive_and_autoscale_api(base, editor, viewer, other):
    status, proj, _ = request(base, "POST", "/api/v1/projects", editor, {"slug": "autoscale-app", "spec": SPEC})
    expect(status, 201)
    pid = proj["id"]
    commit = "5" * 40
    node = str(uuid4())
    login = "acceptance_autoscale_node"
    compose("run", "--rm", "-T", "--no-deps", "operator", "approve-source",
            "alpha", "autoscale-app", "example/fixture", commit)
    sql(f"""
        CREATE ROLE {login} LOGIN IN ROLE stratos_executor;
        INSERT INTO execution_nodes(id,login_name,cpu_millis,memory_mib) VALUES('{node}','{login}',4000,4096);
        SELECT report_execution_node('{node}',4000,4096);
        INSERT INTO private_project_routes(tenant_id,project_id,node_id,hostname)
            SELECT tenant_id,id,'{node}','autoscale.stratos.test' FROM projects WHERE id='{pid}';
    """)

    def ready_release(port):
        _, d, _ = request(base, "POST", f"/api/v1/projects/{pid}/deploy", editor, {"commit": commit}, key=str(uuid4()))
        did = d["id"]
        sql(f"""
            UPDATE deployments SET state='READY',endpoints='[{{"port":{port}}}]'::jsonb WHERE id='{did}';
            INSERT INTO node_reservations(deployment_id,node_id,cpu_millis,memory_mib) VALUES('{did}','{node}',250,128);
        """)
        expect(sql(f"SELECT confirm_private_route('{node}','{pid}','{did}')", login), "t")
        return did

    blue = ready_release(18111)
    green = ready_release(18112)
    expect(request(base, "POST", f"/api/v1/projects/{pid}/rollback", viewer, {"expected_active_deployment_id": green})[0], 403)
    expect(request(base, "POST", f"/api/v1/projects/{pid}/rollback", other, {"expected_active_deployment_id": green})[0], 404)
    rb_status, rb_body, _ = request(base, "POST", f"/api/v1/projects/{pid}/rollback", editor, {"expected_active_deployment_id": green})
    expect(rb_status, 200)
    expect(rb_body["restored_deployment_id"], blue)
    expect(sql(f"SELECT confirm_private_route('{node}','{pid}','{blue}')", login), "t")

    _, c_dep, _ = request(base, "POST", f"/api/v1/projects/{pid}/deploy", editor,
                          {"commit": commit, "canary": {"baseline_weight": 90, "candidate_weight": 10, "sample_size": 5, "max_error_rate": 0.05}},
                          key=str(uuid4()))
    cid = c_dep["id"]
    sql(f"""
        UPDATE deployments SET state='READY',endpoints='[{{"port":18113}}]'::jsonb WHERE id='{cid}';
        INSERT INTO node_reservations(deployment_id,node_id,cpu_millis,memory_mib) VALUES('{cid}','{node}',250,128);
    """)
    expect(request(base, "POST", f"/api/v1/projects/{pid}/deployments/{cid}/canary/pause", editor)[0], 200)
    # Concurrent plain deployment must be rejected (409) while an active canary owns the project
    expect(request(base, "POST", f"/api/v1/projects/{pid}/deploy", editor, {"commit": commit}, key=str(uuid4()))[0], 409)
    expect(sql(f"SELECT analyze_canary('{cid}',1::smallint,10,0,10,0)"), "paused")
    expect(request(base, "POST", f"/api/v1/projects/{pid}/deployments/{cid}/canary/resume", viewer)[0], 403)
    expect(request(base, "POST", f"/api/v1/projects/{pid}/deployments/{cid}/canary/resume", other)[0], 404)
    expect(request(base, "POST", f"/api/v1/projects/{pid}/deployments/{cid}/canary/resume", editor)[0], 200)
    expect(request(base, "POST", f"/api/v1/projects/{pid}/deployments/{cid}/canary/rollback", editor)[0], 200)
    expect(sql(f"SELECT state FROM deployments WHERE id='{cid}'"), "FAILED")

    # Failed canary during build/runtime must automatically clean up canary_rollouts so future canaries succeed
    _, failed_c, _ = request(base, "POST", f"/api/v1/projects/{pid}/deploy", editor,
                             {"commit": commit, "canary": {"baseline_weight": 90, "candidate_weight": 10, "sample_size": 5, "max_error_rate": 0.05}},
                             key=str(uuid4()))
    sql(f"UPDATE deployments SET state='FAILED' WHERE id='{failed_c['id']}'")
    expect(sql(f"SELECT count(*) FROM canary_rollouts WHERE project_id='{pid}'"), "0")

    # Verify operator canary promote endpoint activates candidate and cleans rollout
    _, promo_c, _ = request(base, "POST", f"/api/v1/projects/{pid}/deploy", editor,
                            {"commit": commit, "canary": {"baseline_weight": 90, "candidate_weight": 10, "sample_size": 5, "max_error_rate": 0.05}},
                            key=str(uuid4()))
    promo_id = promo_c["id"]
    sql(f"""
        UPDATE deployments SET state='READY',endpoints='[{{"port":18114}}]'::jsonb WHERE id='{promo_id}';
        INSERT INTO node_reservations(deployment_id,node_id,cpu_millis,memory_mib) VALUES('{promo_id}','{node}',250,128);
    """)
    expect(request(base, "POST", f"/api/v1/projects/{pid}/deployments/{promo_id}/canary/promote", editor)[0], 200)
    expect(sql(f"SELECT active_deployment_id FROM private_project_routes WHERE project_id='{pid}'"), promo_id)

    pol = {"enabled": True, "mode": "predictive", "min_replicas": 1, "max_replicas": 5,
           "target_rps": 40, "target_p95_ms": 100, "cooldown_seconds": 0}
    expect(request(base, "GET", f"/api/v1/projects/{pid}/autoscale", other)[0], 404)
    expect(request(base, "PUT", f"/api/v1/projects/{pid}/autoscale", viewer, pol)[0], 403)
    expect(request(base, "PUT", f"/api/v1/projects/{pid}/autoscale", other, pol)[0], 404)
    expect(request(base, "PUT", f"/api/v1/projects/{pid}/autoscale", editor, pol)[0], 200)
    expect(request(base, "POST", f"/api/v1/projects/{pid}/autoscale/evaluate", editor,
                   {"rps_history": [-5, 10], "p95_latency_ms": 20, "requests": 10, "errors": 0})[0], 422)
    ev_status, ev_body, _ = request(base, "POST", f"/api/v1/projects/{pid}/autoscale/evaluate", editor,
                                    {"rps_history": [20, 45, 95], "p95_latency_ms": 25, "requests": 100, "errors": 0})
    expect(ev_status, 200)
    expect(ev_body["target_replicas"] >= 3, True)
    # Inject error-budget burn (20 errors on 100 requests > 1% allowed) and confirm scale-down is blocked.
    burn_status, burn_body, _ = request(base, "POST", f"/api/v1/projects/{pid}/autoscale/evaluate", editor,
                                        {"rps_history": [10, 10, 10], "p95_latency_ms": 10, "requests": 100, "errors": 20})
    expect(burn_status, 200)
    expect("error-budget" in burn_body["reason"], True)
    print("PASS canary operator controls, blue-green rollback API, predictive autoscale and SLO error budget", flush=True)


def exercise_supply_chain_and_observability(base, editor, viewer, other):
    with urlopen(base + "/metrics", timeout=8) as metrics_resp:
        expect(metrics_resp.status, 200)
        expect(bool(metrics_resp.headers.get("X-Request-ID")), True)
        expect(metrics_resp.headers.get("Traceparent", "").startswith("00-"), True)
        body = metrics_resp.read().decode()
        expect("stratos_api_requests_total" in body and "stratos_db_ready 1" in body, True)

    s, proj, _ = request(base, "POST", "/api/v1/projects", editor, {"slug": "supply-obs", "spec": SPEC})
    expect(s, 201)
    pid = proj["id"]
    commit = "6" * 40
    compose("run", "--rm", "-T", "--no-deps", "operator", "approve-source",
            "alpha", "supply-obs", "example/repo", commit)
    _, dep, _ = request(base, "POST", f"/api/v1/projects/{pid}/deploy", editor, {"commit": commit}, key=str(uuid4()))
    did = dep["id"]

    # Secret & plain env vars: masked on read, multiline rejected, tenant isolated, readable only by owning executor node.
    expect(request(base, "PUT", f"/api/v1/projects/{pid}/env", viewer, {"key": "API_KEY", "value": "secret123", "is_secret": True})[0], 403)
    expect(request(base, "PUT", f"/api/v1/projects/{pid}/env", other, {"key": "API_KEY", "value": "secret123", "is_secret": True})[0], 404)
    expect(request(base, "GET", f"/api/v1/projects/{pid}/env", other)[0], 404)
    expect(request(base, "PUT", f"/api/v1/projects/{pid}/env", editor, {"key": "BAD_NL", "value": "a\nb", "is_secret": False})[0], 422)
    expect(request(base, "PUT", f"/api/v1/projects/{pid}/env", editor, {"key": "API_KEY", "value": "secret123", "is_secret": True})[0], 200)
    expect(request(base, "PUT", f"/api/v1/projects/{pid}/env", editor, {"key": "APP_MODE", "value": "prod", "is_secret": False})[0], 200)
    _, env_items, _ = request(base, "GET", f"/api/v1/projects/{pid}/env", viewer)
    by_key = {item["key"]: item for item in env_items}
    expect(by_key["API_KEY"]["value"], "••••••••")
    expect(by_key["APP_MODE"]["value"], "prod")
    expect(request(base, "DELETE", f"/api/v1/projects/{pid}/env/APP_MODE", viewer)[0], 403)
    expect(request(base, "DELETE", f"/api/v1/projects/{pid}/env/APP_MODE", other)[0], 404)
    expect(request(base, "DELETE", f"/api/v1/projects/{pid}/env/APP_MODE", editor)[0], 204)

    # DB-level env var & scan privilege boundaries
    env_node = str(uuid4())
    other_node = str(uuid4())
    sql(f"""
        CREATE ROLE acceptance_env_owner LOGIN IN ROLE stratos_executor;
        CREATE ROLE acceptance_env_other LOGIN IN ROLE stratos_executor;
        INSERT INTO execution_nodes(id,login_name,cpu_millis,memory_mib)
            VALUES('{env_node}','acceptance_env_owner',1000,1024),('{other_node}','acceptance_env_other',1000,1024);
        INSERT INTO node_reservations(deployment_id,node_id,cpu_millis,memory_mib) VALUES('{did}','{env_node}',250,128);
    """)
    expect(sql(f"SELECT has_function_privilege('stratos_app','read_deployment_env_vars(uuid,uuid)','EXECUTE')"), "f")
    expect(sql(f"SELECT read_deployment_env_vars('{other_node}','{did}')", "acceptance_env_other"), "{}")
    expect(json.loads(sql(f"SELECT read_deployment_env_vars('{env_node}','{did}')", "acceptance_env_owner")),
           {"API_KEY": "secret123"})

    # Provenance & scan findings (passed and rejected findings + privilege check)
    sql("CREATE ROLE acceptance_scanner LOGIN IN ROLE stratos_builder")
    expect(sql(f"SELECT has_function_privilege('stratos_app','record_scan_finding(uuid,text,text,integer,integer,integer,integer,text)','EXECUTE')"), "f")
    expect(sql(f"SELECT record_scan_finding('{did}','trivy','passed',0,0,0,12,'clean scan')", "acceptance_scanner"), "t")
    expect(sql(f"SELECT record_scan_finding('{did}','trivy','rejected',1,1,0,12,'CVE policy test')", "acceptance_scanner"), "t")
    expect(request(base, "GET", f"/api/v1/projects/{pid}/deployments/{did}/provenance", other)[0], 404)
    prov_status, prov, _ = request(base, "GET", f"/api/v1/projects/{pid}/deployments/{did}/provenance", viewer)
    expect(prov_status, 200)
    expect(prov["commit"], commit)
    expect(len(prov["findings"]), 2)
    expect(any(f["sbom_package_count"] == 12 and f["status"] == "passed" for f in prov["findings"]), True)
    expect(any(f["status"] == "rejected" and f["critical_count"] == 1 for f in prov["findings"]), True)

    # GitHub webhook HMAC-SHA256 verification and concurrent duplicate delivery deduplication
    hook_payload = json.dumps({"after": commit, "repository": {"full_name": "example/repo"}}).encode()
    sig = "sha256=" + hmac.new(WEBHOOK_SECRET.encode(), hook_payload, hashlib.sha256).hexdigest()
    delivery = "gh-delivery-" + secrets.token_hex(6)
    req_bad = Request(base + "/api/v1/webhooks/github", hook_payload,
                      {"Content-Type": "application/json", "X-GitHub-Delivery": delivery,
                       "X-GitHub-Event": "push", "X-Hub-Signature-256": "sha256=" + "0" * 64}, method="POST")
    try:
        with urlopen(req_bad, timeout=8) as r:
            raise AssertionError(f"unexpected webhook accept: {r.status}")
    except HTTPError as err:
        expect(err.code, 401)

    def send_good_hook(_):
        r = Request(base + "/api/v1/webhooks/github", hook_payload,
                    {"Content-Type": "application/json", "X-GitHub-Delivery": delivery,
                     "X-GitHub-Event": "push", "X-Hub-Signature-256": sig}, method="POST")
        try:
            with urlopen(r, timeout=8) as resp:
                expect(json.loads(resp.read())["approved"], True)
                return resp.status
        except HTTPError as err:
            return err.code

    with ThreadPoolExecutor(2) as pool:
        expect(sorted(pool.map(send_good_hook, range(2))), [202, 409])

    t_status, traces, _ = request(base, "GET", "/api/v1/observability/traces", editor)
    expect(t_status, 200)
    expect(any(span["deployment_id"] == did for span in traces), True)
    other_traces_status, other_traces, _ = request(base, "GET", "/api/v1/observability/traces", other)
    expect(other_traces_status, 200)
    expect(any(span.get("deployment_id") == did for span in other_traces), False)
    ov_status, ov, _ = request(base, "GET", "/api/v1/overview", viewer)
    expect(ov_status, 200)
    expect(ov["project_count"] >= 1, True)
    print("PASS Prometheus metrics, W3C tracing, secret redaction, provenance and GitHub webhooks", flush=True)


def exercise_clean_host_restore():
    clean_pg = "stratos-clean-pg-" + PROJECT
    clean_api = "stratos-clean-api-" + PROJECT
    owner_pw = secrets.token_hex(16)
    app_pw = secrets.token_hex(16)
    network = PROJECT + "_control"
    # Capture binary dump via stdout bytes
    raw_dump = subprocess.run(
        ["docker", "compose", "-p", PROJECT, *(["-f", "docker-compose.yml", "-f", "workers/local-db.yml"] if WORKER_WAKE else []),
         "exec", "-T", "postgres", "pg_dump", "-U", "stratos_owner", "-Fc", "stratos"],
        cwd=ROOT, env=ENV, check=True, capture_output=True, timeout=60,
    ).stdout
    subprocess.run([
        "docker", "run", "--detach", "--network", network, "--name", clean_pg,
        "-e", "POSTGRES_DB=stratos", "-e", "POSTGRES_USER=stratos_owner",
        "-e", f"POSTGRES_PASSWORD={owner_pw}", "postgres:16.16-bookworm",
    ], cwd=ROOT, check=True, capture_output=True, text=True, timeout=60)
    try:
        for _ in range(60):
            if subprocess.run(["docker", "exec", clean_pg, "psql", "-h", "127.0.0.1", "-XAt",
                               "-U", "stratos_owner", "-d", "stratos", "-c", "SELECT 1"],
                              capture_output=True).returncode == 0:
                break
            time.sleep(0.5)
        else:
            raise AssertionError("clean-host PostgreSQL did not become ready")
        # Recreate all required roles on the clean host before restoring the dump.
        role_sql = (f"CREATE ROLE stratos_app LOGIN PASSWORD '{app_pw}';\n"
                    "CREATE ROLE stratos_builder NOLOGIN;\n"
                    "CREATE ROLE stratos_executor NOLOGIN;\n")
        extra_roles = sql("SELECT rolname FROM pg_roles WHERE rolname LIKE 'acceptance_%' ORDER BY rolname").splitlines()
        for role in extra_roles:
            role_sql += f"CREATE ROLE {role} LOGIN IN ROLE stratos_executor, stratos_builder;\n"
        subprocess.run(["docker", "exec", "-i", clean_pg, "psql", "-X", "-v", "ON_ERROR_STOP=1",
                        "-U", "stratos_owner", "-d", "stratos"], input=role_sql, text=True, check=True,
                       capture_output=True, timeout=30)
        subprocess.run(["docker", "exec", "-i", clean_pg, "pg_restore", "-U", "stratos_owner",
                        "--exit-on-error", "--single-transaction", "-d", "stratos"],
                       input=raw_dump, check=True, capture_output=True, timeout=60)
        priv = subprocess.run(["docker", "exec", clean_pg, "psql", "-XAt", "-U", "stratos_owner", "-d", "stratos",
                               "-c", "SELECT has_table_privilege('stratos_app','deployments','SELECT') AND "
                                     "NOT has_table_privilege('stratos_app','api_tokens','INSERT')"],
                              check=True, capture_output=True, text=True, timeout=15).stdout.strip()
        expect(priv, "t")
        app_image = f"{PROJECT}-foundation:local"
        with tempfile.TemporaryDirectory() as secret_dir:
            os.chmod(secret_dir, 0o755)
            pw_file = Path(secret_dir) / "app.pw"
            pw_file.write_text(app_pw)
            os.chmod(pw_file, 0o644)
            subprocess.run([
                "docker", "run", "--detach", "--network", network, "--name", clean_api,
                "--publish", "127.0.0.1::8080/tcp",
                "-v", f"{secret_dir}:/run/app:ro",
                "-e", f"PGHOST={clean_pg}", "-e", "PGDATABASE=stratos", "-e", "PGSSLMODE=disable",
                "-e", "PGUSER=stratos_app", "-e", "STRATOS_DB_PASSWORD_FILE=/run/app/app.pw",
                "-e", "STRATOS_LISTEN=0.0.0.0:8080", app_image, "serve",
            ], cwd=ROOT, check=True, capture_output=True, text=True, timeout=60)
            mapped = subprocess.run(["docker", "port", clean_api, "8080/tcp"], check=True,
                                    capture_output=True, text=True).stdout.strip().split(":")[-1]
            clean_url = f"http://127.0.0.1:{mapped}/readyz"
            for _ in range(30):
                try:
                    with urlopen(clean_url, timeout=2) as resp:
                        if resp.status == 204:
                            break
                except Exception:
                    pass
                time.sleep(0.25)
            else:
                raise AssertionError("API failed readiness check against clean-host restored PostgreSQL")
        print("PASS clean-host role, secret, schema and API readiness recovery drill", flush=True)
    finally:
        for cname in (clean_api, clean_pg):
            subprocess.run(["docker", "rm", "-f", cname], check=False,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def exercise_backup_restore():
    # Restore into another database in this disposable cluster. Roles stay in
    # place so the check also exercises restore of the schema's grants.
    compose("exec", "-T", "postgres", "createdb", "-U", "stratos_owner",
            "-T", "template0", "stratos_restore")
    compose("exec", "-T", "postgres", "bash", "-euo", "pipefail", "-c",
            "pg_dump -U stratos_owner -Fc stratos | "
            "pg_restore -U stratos_owner --exit-on-error --single-transaction -d stratos_restore")
    for table in ("schema_migrations", "projects", "audit_records", "deployments", "deployment_heads",
                  "deployment_jobs", "deployment_events", "execution_nodes", "node_reservations",
                  "private_project_routes", "rolling_release_requests", "deployment_incidents"):
        fingerprint = f"SELECT md5(string_agg(to_jsonb(item)::text, E'\\n' ORDER BY to_jsonb(item)::text)) FROM {table} item"
        expect(sql(fingerprint, database="stratos_restore"), sql(fingerprint))
    expect(sql("SELECT has_table_privilege('stratos_app','deployments','SELECT') AND "
               "NOT has_table_privilege('stratos_app','api_tokens','INSERT')",
               database="stratos_restore"), "t")
    print("PASS logical backup and restore preserves deployment state, migration history and grants", flush=True)


def exercise():
    compose("up", "-d", "--build", "api")
    base = ready()
    expect(sql("SELECT count(*) FROM schema_migrations"), str(len(list((ROOT / "control-plane/migrations").glob("*.sql")))))
    compose("run", "--rm", "-T", "--no-deps", "migrate")
    expect(sql("SELECT count(*) FROM schema_migrations"), str(len(list((ROOT / "control-plane/migrations").glob("*.sql")))))
    expect(sql("SELECT has_table_privilege('stratos_app','api_tokens','INSERT') OR "
               "has_schema_privilege('stratos_app','public','CREATE')"), "f")
    print("PASS startup, migration replay and database privilege boundary", flush=True)

    editor, token_id = issue("alpha", "owner", "editor")
    viewer, _ = issue("alpha", "observer", "viewer")
    other, _ = issue("beta", "owner", "editor")
    collection = "/api/v1/projects"
    data = {"slug": "example", "spec": SPEC}
    expect(request(base, "POST", collection, body=data)[0], 401)
    expect(request(base, "POST", collection, viewer, data)[0], 403)
    expect(request(base, "POST", collection, editor, {**data, "tenant_id": "beta"})[0], 400)
    expect(request(base, "POST", collection, editor, {**data, "spec": {}})[0], 422)
    status, project, headers = request(base, "POST", collection, editor, data)
    expect(status, 201)
    path = collection + "/" + project["id"]
    expect(headers["Location"], path)
    expect(headers["ETag"], '"1"')
    expect(project["observed_generation"], 0)
    expect(request(base, "POST", collection, editor, data)[0], 409)
    expect(request(base, "POST", collection, other, data)[0], 201)
    expect(request(base, "GET", path, other)[0], 404)
    expect(request(base, "GET", path, viewer)[0], 200)
    expect(request(base, "GET", collection)[0], 401)
    for token, role in ((viewer, "viewer"), (editor, "editor")):
        listing = request(base, "GET", collection, token)[1]
        expect(listing["role"], role)
        expect([item["id"] for item in listing["projects"]], [project["id"]])
    expect(request(base, "GET", collection + "?after=example", viewer)[1]["projects"], [])
    expect(request(base, "GET", path + "/deployments", other)[0], 404)
    expect(request(base, "GET", path + "/deployments", viewer)[1], [])
    with urlopen(base + "/dashboard", timeout=8) as dashboard:
        expect(dashboard.status, 200)
        expect("frame-ancestors 'none'" in dashboard.headers["Content-Security-Policy"], True)
        html = dashboard.read()
        expect(b'STRATOS Operations' in html, True)
        expect(b'id="incidents"' in html, True)
    with urlopen(base + "/dashboard/app.js", timeout=8) as script:
        expect(script.status, 200)
        expect("javascript" in script.headers["Content-Type"], True)
    print("PASS private dashboard assets and role-scoped project and deployment views", flush=True)
    expect(request(base, "PUT", path + "/spec", other, SPEC, '"1"')[0], 404)
    expect(request(base, "PUT", path + "/spec", viewer, SPEC, '"1"')[0], 403)
    expect(request(base, "PUT", path + "/spec", editor, SPEC)[0], 428)
    print("PASS authentication, membership, input validation and tenant isolation", flush=True)

    def update(replicas):
        return request(base, "PUT", path + "/spec", editor, {**SPEC, "replicas": replicas}, '"1"')[0]
    with ThreadPoolExecutor(2) as pool:
        expect(sorted(pool.map(update, [2, 3])), [200, 412])
    project_id = project["id"]
    expect(sql(f"SELECT count(*) FROM audit_records WHERE project_id='{project_id}'"), "2")
    compose("restart", "api")
    base = ready()
    status, stored, headers = request(base, "GET", path, editor)
    expect(status, 200)
    expect(stored["resource_version"], 2)
    expect(stored["desired_generation"], 2)
    expect(stored["observed_generation"], 0)
    expect(headers["ETag"], '"2"')
    base = exercise_deployments(base,path,editor,viewer,other)
    exercise_route_state(base, editor, viewer, other)
    exercise_node_placement(base, editor, other)
    exercise_progressive_and_autoscale_api(base, editor, viewer, other)
    exercise_supply_chain_and_observability(base, editor, viewer, other)
    compose("run", "--rm", "-T", "--no-deps", "operator", "revoke-token", token_id)
    expect(request(base, "GET", path, editor)[0], 401)
    print("PASS concurrent writes, audit, restart persistence and token revocation", flush=True)
    exercise_backup_restore()
    exercise_clean_host_restore()

    # This database is isolated under a fresh project name and removed on exit.
    sql("UPDATE schema_migrations SET checksum='intentional-test-drift'")
    failure = compose("run", "--rm", "-T", "--no-deps", "migrate", check=False)
    if failure.returncode == 0 or "checksum mismatch" not in failure.stderr:
        raise AssertionError("migration drift was not rejected as expected")
    print("PASS migration drift rejection", flush=True)


if __name__ == "__main__":
    if not shutil.which("docker"):
        raise SystemExit("Docker with the Compose plugin is required for live acceptance.")
    subprocess.run(["docker", "compose", "version"], check=True)
    try:
        exercise()
    except subprocess.CalledProcessError as exc:
        # Never print stdout from an operator invocation that may return a token.
        print(exc.stderr, flush=True)
        raise
    finally:
        compose("down", "-v", "--remove-orphans")
