"""Exercise a real approved release and inspect its containers on the execution node."""
import argparse
import http.client
import json
import os
import time
from uuid import UUID, uuid4

from .build import DIGEST
from .runtime import Engine, is_ready, loopback_port
from .source import COMMIT


def resource_check(item, spec, image_id):
    host = item["HostConfig"]
    expected = {"NanoCpus": spec["cpu_millis"] * 1_000_000,
                "Memory": spec["memory_mib"] << 20, "MemorySwap": spec["memory_mib"] << 20,
                "PidsLimit": 64, "ReadonlyRootfs": True, "Privileged": False}
    if (any(host.get(k) != v for k, v in expected.items()) or item["Image"] != image_id
            or not item["State"]["Running"] or item["Config"]["User"] != "65532:65532"
            or "ALL" not in (host.get("CapDrop") or [])):
        raise RuntimeError("running container differs from the expected image or resource policy")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("project", type=UUID)
    parser.add_argument("commit")
    parser.add_argument("--key", type=UUID, help="reuse a previous submission after interruption")
    parser.add_argument("--api-port", type=int, default=8080)
    parser.add_argument("--rolling", action="store_true", help="exercise a rolling deployment")
    parser.add_argument("--expect", choices=("ready", "source", "signature"), default="ready")
    args = parser.parse_args()
    if not COMMIT.fullmatch(args.commit):
        parser.error("expected the approved 40-character commit")
    engine = Engine()
    path = f"/api/v1/projects/{args.project}"
    token = os.environ["STRATOS_API_TOKEN"]

    def api(method, url, body=None, key=None):
        conn = http.client.HTTPConnection("127.0.0.1", args.api_port, timeout=8)
        headers = {"Authorization": "Bearer " + token}
        if key:
            headers.update({"Content-Type":"application/json", "Idempotency-Key":str(key)})
        try:
            conn.request(method, url, json.dumps(body) if body is not None else None, headers)
            response = conn.getresponse()
            if response.status not in (200,202):
                raise RuntimeError(f"{method} {url} returned HTTP {response.status}")
            return json.load(response)
        finally:
            conn.close()

    project = api("GET", path)
    key = args.key or uuid4()
    print(f"Request key {key}", flush=True)
    body = {"commit": args.commit}
    if args.rolling:
        if args.expect != "ready":
            parser.error("rolling acceptance requires --expect ready")
        body["rolling"] = {"max_surge": 1, "max_unavailable": 0, "min_ready_seconds": 2,
                           "timeout_seconds": 180, "drain_grace_seconds": 1}
    accepted = api("POST", path + "/deploy", body, key)
    if args.rolling and accepted.get("rolling") != body["rolling"]:
        raise RuntimeError("API did not persist the requested rolling strategy")
    deployment = str(UUID(accepted["id"]))
    url = path + "/deployments/" + deployment
    print(f"Deployment {deployment}", flush=True)
    deadline = time.monotonic() + (660 if args.rolling else 2400)
    prior = None
    while time.monotonic() < deadline:
        status = api("GET", url)
        if status["state"] != prior:
            prior = status["state"]
            print(prior, flush=True)
        if prior == "READY":
            if args.expect != "ready":
                raise RuntimeError("faulted deployment unexpectedly reached READY")
            break
        if prior == "FAILED" and args.expect != "ready":
            events = []
            after = 0
            while True:
                page = api("GET", f"{url}/events?after={after}")
                events.extend(page)
                if len(page) < 100:
                    break
                after = page[-1]["sequence"]
            source_failure = args.expect == "source"
            state = "FETCHING_SOURCE" if source_failure else "SCHEDULING"
            next_state = "BUILDING" if source_failure else "STARTING"
            # The bounded Git fetch uses a POSIX shell wrapper.
            program = "sh" if source_failure else "cosign"
            # Cleanup can append a second FAILED event after the worker's failure.
            failure = next((event["reason"] for event in events if event["state"] == "FAILED"), "")
            if (not failure.startswith(program + " failed with exit ")
                    or not any(event["state"] == state for event in events)
                    or any(event["state"] == next_state for event in events)
                    or bool(status["image"]) == source_failure):
                states = [event["state"] for event in events if event["state"] != "BUILD_PROGRESS"]
                raise RuntimeError(
                    f"unexpected failure evidence for {args.expect} at {url}/events: "
                    f"{failure or 'no failure event'}; states={states}; image_recorded={bool(status['image'])}"
                )
            containers = engine.call("container", "ls", "-a", "--filter",
                                     "label=stratos.deployment=" + deployment, "--format", "{{.ID}}")
            if containers:
                raise RuntimeError("faulted deployment still has containers")
            print(f"PASS {args.expect} rejection for deployment {deployment}: {failure}")
            return
        if prior in {"FAILED", "SUPERSEDED"}:
            raise RuntimeError(f"deployment ended in {prior}, see {url}/events")
        time.sleep(2)
    else:
        raise TimeoutError(f"deployment {deployment} did not reach READY (last API state: {prior})")
    image = status["image"]
    if (status["commit"] != args.commit or status["spec_version"] != project["resource_version"]
            or not DIGEST.fullmatch(image.rpartition("@")[2])):
        raise RuntimeError("commit, project version or OCI identity mismatch")
    image_data = engine.inspect("image",image)
    if image not in image_data["RepoDigests"]:
        raise RuntimeError("node image has a different registry digest")
    spec = project["spec"]
    expected_indices = set(range(spec["replicas"]))
    ids = engine.call("container","ls","--no-trunc","--filter","label=stratos.deployment="+deployment,
                      "--format","{{.ID}}").splitlines()
    for identity in ids:
        item = engine.inspect("container",identity)
        labels = item["Config"]["Labels"]
        if labels.get("stratos.role") == "ingress":
            continue
        if labels.get("stratos.project") != str(args.project) or labels.get("stratos.managed") != "true" or labels.get("stratos.deployment") != deployment:
            raise RuntimeError("unexpected container ownership")
        expected_indices.remove(int(labels["stratos.replica"]))
        resource_check(item,spec,image_data["Id"])
        relay = engine.inspect("container",f"stratos-{deployment}-{int(labels['stratos.replica'])}-ingress")
        if (relay["Config"]["Labels"].get("stratos.deployment") != deployment or
                not is_ready({"port":loopback_port(relay,8080)})):
            raise RuntimeError("independent loopback readiness probe failed")
    if expected_indices:
        raise RuntimeError("missing running replicas on this node")
    print(json.dumps({"result":"passed","deployment":deployment,"commit":args.commit,
                      "image":image,"running_replicas":spec["replicas"]}, indent=2))


if __name__ == "__main__":
    main()
