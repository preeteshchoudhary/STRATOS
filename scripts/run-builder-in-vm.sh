#!/usr/bin/env bash
# Run inside the resource-limited builder unit.
set -euo pipefail
umask 077
export PYTHONPATH="$1" STRATOS_BASE_IMAGES="$2"
export STRATOS_REGISTRY=127.0.0.1:5443/stratos DOCKER_CONFIG="$HOME/.stratos-registry"
export STRATOS_SIGNING_KEY="$HOME/.stratos-signing/cosign.key"
export STRATOS_GIT_REPOSITORY=preeteshchoudhary/stratos-sample-app
export STRATOS_GIT_TOKEN_FILE="$HOME/.stratos-source/token"
export XDG_RUNTIME_DIR=/tmp/runtime STRATOS_BUILD_SCRATCH=/tmp/scratch
export STRATOS_BUILDKIT_SOCKET=/tmp/runtime/buildkit.sock
export SSL_CERT_FILE=/tmp/trusted-ca.pem
mkdir -m 700 "$XDG_RUNTIME_DIR" "$STRATOS_BUILD_SCRATCH"
cat /etc/ssl/certs/ca-certificates.crt "$DOCKER_CONFIG/ca.crt" > "$SSL_CERT_FILE"
export COSIGN_PASSWORD="$(cat "$HOME/.stratos-signing/password")"
cat > /tmp/buildkit.toml <<'CONFIG'
[registry."127.0.0.1:5443"]
  http = false
  insecure = false
  ca = ["/tmp/trusted-ca.pem"]
CONFIG
# Forward only the private TLS registry into the daemon's private loopback.
socat UNIX-LISTEN:/tmp/runtime/registry.sock,fork,mode=0600 TCP4:127.0.0.1:5443 &
bridge=$!
cat > /tmp/check-registry-links <<'CHECK'
#!/bin/sh
set -eu
for url in https://127.0.0.1:5443/v2/ https://cgr.dev/v2/; do
  echo "BuildKit network check: $url" >> /tmp/network-check
  status=$(curl --noproxy '*' --cacert /tmp/trusted-ca.pem --silent --show-error \
    --retry 2 --retry-connrefused --connect-timeout 5 --max-time 15 -o /dev/null -w '%{http_code}' "$url")
  echo "HTTP $status" >> /tmp/network-check
  case "$url:$status" in
    https://127.0.0.1:5443/v2/:401|https://cgr.dev/v2/:200|https://cgr.dev/v2/:401) ;;
    *) exit 1 ;;
  esac
done
CHECK
rootlesskit --net=slirp4netns --disable-host-loopback --copy-up=/etc sh -ec '
  socat TCP4-LISTEN:5443,bind=127.0.0.1,reuseaddr,fork UNIX-CONNECT:/tmp/runtime/registry.sock &
  sh /tmp/check-registry-links || exit 1
  exec buildkitd --rootless --config /tmp/buildkit.toml --root /tmp/buildkit-state \
    --addr unix:///tmp/runtime/buildkit.sock --oci-worker=true --containerd-worker=false \
    --oci-worker-snapshotter=native --oci-worker-binary /usr/local/bin/buildkit-runc
' >/tmp/daemon.log 2>&1 &
daemon=$!
trap 'kill "$daemon" "$bridge" 2>/dev/null || true' EXIT
for attempt in {1..120}; do
  if [[ -S "$STRATOS_BUILDKIT_SOCKET" ]] && buildctl --addr "unix://$STRATOS_BUILDKIT_SOCKET" debug workers >/dev/null 2>&1; then break; fi
  kill -0 "$daemon" || break
  sleep 1
done
if [[ -f /tmp/network-check ]]; then cat /tmp/network-check; fi
if ! buildctl --addr "unix://$STRATOS_BUILDKIT_SOCKET" debug workers; then tail -20 /tmp/daemon.log >&2; exit 1; fi
if [[ ${3:-} == worker ]]; then
  export PGHOST=127.0.0.1 PGPORT=55432 PGDATABASE=stratos
  export PGPASSFILE="$HOME/.stratos-db/build.pgpass"
  PGUSER=$(cut -d: -f4 "$PGPASSFILE")
  export PGUSER
  "$HOME/.stratos-venv/bin/python" -m stratos_worker.worker build --check
  "$HOME/.stratos-venv/bin/python" -m stratos_worker.worker build
  exit
fi
python3 -u - <<'PY'
import json
import os
from pathlib import Path
from uuid import uuid4
from stratos_worker.build import build

job = dict(id=str(uuid4()), tenant_id="014bf317-f351-4eb6-a406-d82006883615",
           project_id="f497c07a-3861-4a06-8415-c0329d8c9f6e",
           repository=os.environ["STRATOS_GIT_REPOSITORY"],
           commit_sha="eef2e1277e3ca19467c703e69df8391ec1910b53")
directory = Path.home() / ".stratos-build-results"
directory.mkdir(mode=0o700, exist_ok=True)
path = directory / (job["id"] + ".json")
record = {"job": job, "events": [], "outcome": "running"}
def save():
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(record) + "\n")
    tmp.replace(path)
def report(stage, reason):
    print(stage, reason)
    record["events"].append({"stage":stage, "reason":reason})
    save()
print("Build evidence:",path)
save()
try:
    result = build(job, report)
    if result["evidence"]["context_index_sha256"] != "230aaafe17f643a2114be10f77ab18048dd6345cbf19eaa482b5ac708ef23da5":
        raise RuntimeError("unexpected source context digest")
    record.update(outcome="passed", result=result)
except Exception as exc:
    record.update(outcome="failed", error=str(exc))
    raise
finally:
    save()
print("PASS private sample built, scanned, inventoried and signed", result["image"])
PY
