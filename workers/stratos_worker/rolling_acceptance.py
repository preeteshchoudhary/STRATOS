"""Exercise a bounded rolling replacement against the private VM router."""
import argparse
import http.client
import json
import os
from pathlib import Path
import threading
import time
from uuid import uuid4

from .rolling import Policy
from .rolling_runtime import replace_release
from .route_publication import write_snapshot
from .runtime import Engine, launch
from .worker import node_slot


HOST = "rolling.stratos.test"


class FixtureRoute:
    def __init__(self, directory, port):
        self.snapshot = directory / "snapshots/routes.json"
        self.ack = directory / "ack/routes.json"
        current = json.loads(self.snapshot.read_text())
        self.version = current["version"]
        self.port = port
        self.published = [[endpoint["port"] for route in current["routes"]
                           for endpoint in route["endpoints"]]]
        self.interrupt = False

    def publish(self, endpoints):
        self.version += 1
        publication = {"version": self.version, "publication": uuid4().hex}
        ports = [endpoint["port"] for endpoint in endpoints]
        routes = [{"host": HOST, "path": "/", "endpoints": [
            {"port": port, "weight": 1} for port in ports
        ]}] if ports else []
        write_snapshot(self.snapshot, {**publication, "routes": routes})
        self.published.append(ports)
        print(f"published snapshot {self.version} with {len(ports)} replica endpoints", flush=True)
        return publication

    def acknowledged(self, publication):
        try:
            matches = json.loads(self.ack.read_text()) == publication
        except FileNotFoundError:
            return False
        if matches and self.interrupt:
            marker = self.snapshot.with_name("interrupted.json")
            write_snapshot(marker, publication)
            print("FAULT injected controller exit after router ack, before replica shutdown", flush=True)
            os._exit(75)
        return matches

    def request(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3)
        try:
            conn.request("GET", "/version", headers={"Host": HOST, "Connection": "close"})
            response = conn.getresponse()
            if response.status != 200:
                raise RuntimeError(f"private route returned HTTP {response.status}")
            return json.load(response)["instance"]
        finally:
            conn.close()


def run(engine, jobs, route, *, interrupt=False, resume=False):
    old, candidate = jobs
    replicas = candidate["replicas"]
    policy = Policy(desired=replicas, max_surge=1, max_unavailable=0,
                    min_ready_seconds=2, timeout_seconds=180, drain_grace_seconds=1)
    initial = route.snapshot.with_name("initial-endpoints.json")
    checkpoint = route.snapshot.with_name("rolling-progress.json")
    if resume:
        marker = json.loads(route.snapshot.with_name("interrupted.json").read_text())
        saved = json.loads(checkpoint.read_text())["progress"]["pending"]
        if saved is None or marker != saved["publication"] or not route.acknowledged(marker):
            raise RuntimeError("cannot resume without the recorded drain acknowledgement")
        old_endpoints = json.loads(initial.read_text())
        if not engine.inspect("container", old_endpoints[int(saved["replica"])]["container"])["State"]["Running"]:
            raise RuntimeError("the interrupted replica was already stopped")
        print("PASS restart found pending drain and its still-running old replica", flush=True)
    else:
        old_endpoints = launch(engine, old, print)["endpoints"]
        write_snapshot(initial, old_endpoints)
        publication = route.publish(old_endpoints)
        deadline = time.monotonic() + 20
        while not route.acknowledged(publication):
            if time.monotonic() >= deadline:
                raise TimeoutError("initial route was not acknowledged")
            time.sleep(0.2)

    old_instances = {engine.inspect("container", item["container"])["Config"]["Hostname"]
                     for item in old_endpoints}
    if not resume and {route.request() for _ in range(replicas * 2)} != old_instances:
        raise RuntimeError("initial traffic did not reach each old replica")
    route.interrupt = interrupt

    sampled = []
    errors = []
    stop = threading.Event()

    def monitor():
        while not stop.is_set():
            try:
                sampled.append(route.request())
            except (OSError, http.client.HTTPException, ValueError, KeyError, RuntimeError) as exc:
                errors.append(str(exc))
            stop.wait(0.15)

    monitor_thread = threading.Thread(target=monitor)
    monitor_thread.start()
    try:
        result = replace_release(
            engine, old, candidate, old_endpoints, route, policy, print,
            checkpoint_path=checkpoint,
        )
    finally:
        stop.set()
        monitor_thread.join()
    if errors or not sampled:
        raise RuntimeError(f"rolling traffic samples={len(sampled)} failures={errors[:3]}")

    new_instances = {engine.inspect("container", item["container"])["Config"]["Hostname"]
                     for item in result.endpoints}
    old_ports = {item["port"] for item in old_endpoints}
    new_ports = {item["port"] for item in result.endpoints}
    saw_mix = any(old_ports.intersection(ports) and new_ports.intersection(ports)
                  for ports in route.published)
    if not saw_mix or len(old_instances | new_instances) != 2 * replicas:
        raise RuntimeError("missing distinct old and new instances in the rolling publication")
    if not set(sampled) <= old_instances | new_instances:
        raise RuntimeError("rolling traffic reached an unknown replica")
    if result.peak_replicas != replicas + 1:
        raise RuntimeError(f"unexpected replica surge: {result.peak_replicas}")
    if any(engine.inspect("container", item["container"])["State"]["Running"] for item in old_endpoints):
        raise RuntimeError("an old replica was not stopped after its route drained")
    if {route.request() for _ in range(replicas * 2)} != new_instances:
        raise RuntimeError("final traffic did not reach each new replica")
    print(json.dumps({"old": old["id"], "candidate": candidate["id"],
                      "replicas": replicas, "peak": result.peak_replicas,
                      "successful_rolling_http_samples": len(sampled)}))
    print("PASS private rolling replacement respected surge, readiness and drain acknowledgement")
    if resume:
        print("PASS controller process restart resumed the rolling checkpoint")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixture", type=Path)
    parser.add_argument("route_dir", type=Path)
    parser.add_argument("port", type=int, nargs="?")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--cleanup", action="store_true")
    mode.add_argument("--interrupt", action="store_true")
    mode.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    fixture = json.loads(args.fixture.read_text())
    jobs = [{**fixture["spec"], "id": release} for release in fixture["releases"]]
    engine = Engine()
    with node_slot(fixture["node"]):
        if args.cleanup:
            for job in jobs:
                engine.cleanup(job)
        else:
            if args.port is None or not 1 <= args.port <= 65535:
                parser.error("a valid router listen port is required")
            run(engine, jobs, FixtureRoute(args.route_dir, args.port),
                interrupt=args.interrupt, resume=args.resume)


if __name__ == "__main__":
    main()
