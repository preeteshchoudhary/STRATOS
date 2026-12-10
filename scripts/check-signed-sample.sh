#!/usr/bin/env bash
# Validate a signed application digest on the dedicated runtime daemon.
set -euo pipefail
cd "$(dirname "$0")/.."
digest=${1:?provide the sha256 digest printed by build-private-sample.sh}
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]]
runtime() { multipass exec stratos-node-1 -- sudo -n -H -u stratos-runtime -- sh -ec 'cd "$HOME"; exec "$@"' sh "$@"; }
work=$(runtime mktemp -d)
trap 'runtime rm -rf -- "$work"' EXIT
COPYFILE_DISABLE=1 tar --no-xattrs --exclude='__pycache__' -C workers -cf - stratos_worker |
  runtime tar -xf - -C "$work"
mkdir -p .stratos-results
log=$(mktemp "$PWD/.stratos-results/runtime-probe.XXXXXXXX")
echo "Mac evidence: $log"
runtime bash -se -- "$work" "$digest" <<'GUEST' 2>&1 | tee "$log"
set -euo pipefail
cd "$1"
export STRATOS_DOCKER_SOCKET="/run/user/$(id -u)/docker.sock"
export DOCKER_CONFIG="$HOME/.stratos-registry"
export SSL_CERT_FILE="$DOCKER_CONFIG/ca.crt"
python3 -u - "$2" <<'PY'
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4
from stratos_worker.runtime import Engine, is_ready, verified_local_image
from stratos_worker.acceptance import resource_check
from stratos_worker.build import DIGEST, image_repository

job = dict(id=str(uuid4()), tenant_id="014bf317-f351-4eb6-a406-d82006883615",
           project_id="f497c07a-3861-4a06-8415-c0329d8c9f6e", cpu_millis=250, memory_mib=128, replicas=2)
repo = image_repository("127.0.0.1:5443/stratos", job["tenant_id"], job["project_id"])
digest = sys.argv[1]
engine = Engine()
image = repo + "@" + digest
subprocess.run(["cosign","verify","--key","/etc/stratos/worker-trust/builder.pub",
                "--insecure-ignore-tlog=true",image], check=True, stdout=subprocess.DEVNULL, timeout=90)
print("PASS application signature verified", image)
cfg = os.environ["DOCKER_CONFIG"]
def manifest(digest):
    raw = subprocess.check_output(["skopeo","inspect","--raw","--authfile",cfg+"/config.json",
                                  "--cert-dir",cfg,"docker://"+repo+"@"+digest], timeout=60)
    if "sha256:"+hashlib.sha256(raw).hexdigest() != digest:
        raise RuntimeError("registry manifest hash mismatch")
    return json.loads(raw)
platform_digest = digest
doc = manifest(digest)
if "manifests" in doc:
    child, = [entry["digest"] for entry in doc["manifests"] if
              entry.get("platform",{}).get("os")=="linux" and entry["platform"].get("architecture")=="arm64"]
    if not DIGEST.fullmatch(child):
        raise RuntimeError("invalid ARM64 manifest digest")
    platform_digest = child
    doc = manifest(child)
expected = doc["config"]["digest"]
if not DIGEST.fullmatch(expected):
    raise RuntimeError("invalid signed configuration digest")
tag = "stratos-runtime-probe:" + job["id"]
print("Signed ARM64 manifest", platform_digest, "config", expected)
# Import only the verified platform manifest, retaining its OCI encoding.
archive = str(Path.cwd() / "signed-image.tar")
subprocess.run(["skopeo","copy","--preserve-digests","--authfile",cfg+"/config.json",
                "--src-cert-dir",cfg,"docker://"+repo+"@"+platform_digest,
                "oci-archive:"+archive+":docker.io/library/"+tag],check=True,timeout=300)
print(engine.call("image","load","--input",archive,timeout=300))
try:
    data = engine.inspect("image",tag)
    print("Daemon image", data.get("Id"), "platform", data.get("Os"), data.get("Architecture"))
    local_id = verified_local_image(data, platform_digest, expected)
    network = engine.network(job)
    endpoints = [engine.workload(job,i,network,local_id,local_id,8081) for i in range(job["replicas"])]
    deadline = time.monotonic()+60
    while not all(is_ready(e) for e in endpoints):
        if time.monotonic() >= deadline:
            raise RuntimeError("loopback /ready check timed out")
        time.sleep(0.5)
    for e in endpoints:
        resource_check(engine.inspect("container",e["container"]),job,local_id)
        print("PASS running replica",e["container"][:12],"/ready on 127.0.0.1:"+str(e["port"]))
finally:
    engine.cleanup(job)
    engine.call("image","rm","--no-prune",tag)
print("PASS signed private sample served /ready on two resource-limited rootless replicas")
PY
GUEST
