#!/usr/bin/env bash
# Build and exercise the private proxy against an existing READY VM deployment.
set -euo pipefail
cd "$(dirname "$0")/.."
deployment=${1:?Supply a READY deployment UUID}
[[ "$deployment" =~ ^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$ ]]
guest() { multipass exec stratos-node-1 -- "$@"; }
work=$(guest mktemp -d)
trap 'guest rm -rf -- "$work"' EXIT
COPYFILE_DISABLE=1 tar --no-xattrs --no-fflags -cf - control-plane |
  guest tar -xf - -C "$work"
guest bash -se -- "$work" "$deployment" <<'VM'
set -euo pipefail
work=$1
deployment=$2
cd /home/ubuntu/stratos-build.De2WObLF
sudo -n docker compose -f docker-compose.yml -f workers/local-db.yml exec -T postgres \
  psql -XAt -v ON_ERROR_STOP=1 -v deployment="$deployment" -U stratos_owner -d stratos \
  > "$work/endpoints.json" <<'SQL'
SELECT endpoints FROM deployments WHERE id = :'deployment'::uuid AND state = 'READY';
SQL
if [[ ! -s "$work/endpoints.json" ]]; then
  echo 'No READY endpoints found for this deployment' >&2
  exit 1
fi
# Inspect the exact deployment on the rootless runtime daemon before rebuilding.
runtime_uid=$(id -u stratos-runtime)
runtime_docker() {
  sudo -n -H -u stratos-runtime docker --host "unix:///run/user/$runtime_uid/docker.sock" "$@"
}
runtime_docker ps -a --filter "label=stratos.deployment=$deployment" \
  --format '{{.ID}} {{.Names}} {{.State}} {{.Ports}}' </dev/null
python3 -u - "$work/endpoints.json" "$deployment" "$runtime_uid" <<'PREFLIGHT'
import http.client
import json
from pathlib import Path
import subprocess
import sys
import time

endpoint_file, deployment, runtime_uid = sys.argv[1:]
endpoints = json.loads(Path(endpoint_file).read_text())
if not isinstance(endpoints, list) or not endpoints:
    raise SystemExit("No backend ports recorded for READY deployment")
runtime = ["sudo", "-n", "-H", "-u", "stratos-runtime", "docker",
           "--host", f"unix:///run/user/{runtime_uid}/docker.sock"]

def probe(host, port, path):
    conn = http.client.HTTPConnection(host, port, timeout=2)
    try:
        conn.request("GET", path, headers={"Connection": "close"})
        status = conn.getresponse().status
        return 200 <= status < 300, f"HTTP {status}"
    except (OSError, http.client.HTTPException) as exc:
        return False, type(exc).__name__
    finally:
        conn.close()

inside_probe = """
import http.client
import sys
try:
    conn = http.client.HTTPConnection(sys.argv[1], int(sys.argv[2]), timeout=2)
    conn.request("GET", sys.argv[3], headers={"Connection": "close"})
    print("HTTP", conn.getresponse().status)
except (OSError, http.client.HTTPException) as exc:
    print(type(exc).__name__)
"""

def probe_from_relay(relay, target, port, path):
    try:
        check = subprocess.run([*runtime, "exec", relay, "python", "-I", "-c",
                                inside_probe, target, str(port), path],
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=6)
    except subprocess.TimeoutExpired:
        return "container exec timed out"
    return check.stdout.strip() if check.returncode == 0 else f"container exec exited {check.returncode}"

unready = False
for index, endpoint in enumerate(endpoints):
    port = endpoint["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise SystemExit("Invalid backend port recorded for READY deployment")
    for attempt in range(1, 4):
        readiness = probe("127.0.0.1", port, "/ready")
        liveness = probe("127.0.0.1", port, "/health")
        print(f"Backend 127.0.0.1:{port} attempt {attempt}: /ready {readiness[1]}, /health {liveness[1]}")
        if readiness[0] and liveness[0]:
            break
        if attempt < 3:
            time.sleep(1)
    else:
        unready = True
        replica = f"stratos-{deployment}-{index}"
        relay = replica + "-ingress"
        for path in ("/ready", "/health"):
            direct = probe_from_relay(relay, replica, 8081, path)
            proxied = probe_from_relay(relay, "127.0.0.1", 8080, path)
            print(f"Replica {index} {path}: app from relay {direct}, relay listener {proxied}")
if unready:
    raise SystemExit("Persisted READY deployment has unreachable or unready backends")
PREFLIGHT
sudo -n docker build --target routing-binary --output "type=local,dest=$work" "$work/control-plane" </dev/null
python3 -u - "$work" <<'PY'
import http.client
import json
from collections import deque
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from uuid import uuid4

work = Path(sys.argv[1])
endpoints = json.loads((work / "endpoints.json").read_text())
if not endpoints:
    raise RuntimeError("expected at least one READY backend")
routes = [{"host": "sample.stratos.test", "path": "/",
           "endpoints": [{"port": endpoint["port"], "weight": 1} for endpoint in endpoints]}]
snapshot = work / "routes.json"
ack_path = work / "routes.ack.json"

def publish(version, entries):
    pending = snapshot.with_suffix(".tmp")
    publication = uuid4().hex
    pending.write_text(json.dumps({"version": version, "routes": entries, "publication": publication}))
    pending.replace(snapshot)
    return {"version": version, "publication": publication}

publish(1, routes)
logs = queue.Queue()
recent = deque(maxlen=20)
with subprocess.Popen(
    [str(work / "stratos-router"), "-listen", "127.0.0.1:0", "-routes", str(snapshot), "-ack", str(ack_path), "-liveness-path", "/health"],
    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
) as router:
    def read_logs():
        for line in router.stderr:
            recent.append(line.rstrip())
            logs.put(line)

    threading.Thread(target=read_logs, daemon=True).start()
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            try:
                line = logs.get(timeout=1)
            except queue.Empty:
                if router.poll() is not None:
                    break
                continue
            match = re.search(r"private router listening on 127\.0\.0\.1:(\d+)$", line)
            if match:
                port = int(match.group(1))
                break
        else:
            raise RuntimeError("router startup timed out")
        if router.poll() is not None:
            raise RuntimeError("router exited during startup")

        def status(host):
            with_connection = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
            try:
                with_connection.request("GET", "/ready", headers={"Host": host})
                return with_connection.getresponse().status
            finally:
                with_connection.close()

        def expect_status(code):
            until = time.monotonic() + 12
            while time.monotonic() < until:
                if status("sample.stratos.test") == code:
                    return
                time.sleep(0.25)
            raise RuntimeError(f"private route did not reach HTTP {code}")

        expect_status(200)
        if status("wrong.stratos.test") != 404:
            raise RuntimeError("unknown host was unexpectedly routed")
        def expect_drained(expected):
            until = time.monotonic() + 12
            while time.monotonic() < until:
                if ack_path.exists() and json.loads(ack_path.read_text()) == expected:
                    return
                time.sleep(0.25)
            raise RuntimeError(f"no drain acknowledgement for snapshot {expected['version']}")

        withdrawn = publish(2, [])
        expect_status(404)
        expect_drained(withdrawn)
        restored = publish(3, routes)
        expect_status(200)
        expect_drained(restored)
    except Exception:
        print("\n".join(recent), file=sys.stderr)
        raise
    finally:
        if router.poll() is None:
            router.terminate()
            try:
                router.wait(timeout=20)
            except subprocess.TimeoutExpired:
                router.kill()
                router.wait()
print("PASS private routing served READY replicas and applied withdrawal and restoration")
PY
VM
