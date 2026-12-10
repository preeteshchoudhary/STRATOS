#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
id=${1:-latest}
[[ "$id" == latest || "$id" =~ ^[0-9a-f]{8}-([0-9a-f]{4}-){3}[0-9a-f]{12}$ ]] || exit 2
builder() { multipass exec stratos-node-1 -- sudo -n -H -u stratos-builder -- "$@"; }
work=$(builder mktemp -d)
trap 'builder rm -rf -- "$work"' EXIT
COPYFILE_DISABLE=1 tar --no-xattrs -C workers -cf - stratos_worker/{__init__,scan,process}.py |
  builder tar -xf - -C "$work"
mkdir -p .stratos-results
log=$(mktemp "$PWD/.stratos-results/sample-scan.XXXXXXXX")
echo "Scan evidence on Mac: $log"
builder bash -se -- "$work" "$id" <<'GUEST' | tee "$log"
set -euo pipefail
umask 077
cd "$1"
export DOCKER_CONFIG="$HOME/.stratos-registry"
export SSL_CERT_FILE="$PWD/trust.pem"
cat /etc/ssl/certs/ca-certificates.crt "$DOCKER_CONFIG/ca.crt" > "$SSL_CERT_FILE"
python3 -u - "$2" <<'PY'
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import UUID
from stratos_worker.scan import ScanRejected, scan_image
from stratos_worker.process import OperationError

directory = Path.home() / ".stratos-build-results"
if sys.argv[1] == "latest":
    for path in sorted(directory.glob("*.json"), key=lambda file: file.stat().st_mtime_ns, reverse=True):
        previous = json.loads(path.read_text())
        error = previous.get("error", "").lower()
        if (previous.get("outcome") == "failed" and ("trivy" in error or error.startswith("scan policy rejected image"))
                and previous.get("job", {}).get("repository") == "preeteshchoudhary/stratos-sample-app"):
            break
    else:
        sys.exit("No failed sample Trivy run found; pass the UUID from the build evidence filename")
    identity = str(UUID(path.stem))
else:
    identity = str(UUID(sys.argv[1]))
print("Build record", identity)
record = json.loads((directory / (identity + ".json")).read_text())
job = record["job"]
if job["id"] != identity or job["repository"] != "preeteshchoudhary/stratos-sample-app":
    sys.exit("Build record does not match requested sample")
repo = f"127.0.0.1:5443/stratos/{UUID(job['tenant_id'])}/{UUID(job['project_id'])}"
cfg = os.environ["DOCKER_CONFIG"]
manifest = subprocess.check_output(["skopeo", "inspect", "--raw", "--authfile", cfg + "/config.json",
                                    "--cert-dir", cfg, "docker://" + repo + ":build-" + identity], timeout=45)
image = repo + "@sha256:" + hashlib.sha256(manifest).hexdigest()
print("Source commit", job["commit_sha"])
print("Scanning published digest", image)
try:
    scan_image(image, os.environ.copy())
except ScanRejected as exc:
    print(str(exc))
    print("SEVERITY | ID | PACKAGE | INSTALLED | FIXED VERSION | STATUS")
    for row in exc.packages:
        print(" | ".join(row[k] or "unlisted" for k in (
            "Severity", "VulnerabilityID", "PkgName", "InstalledVersion", "FixedVersion", "Status")))
    sys.exit(42)
except OperationError as exc:
    sys.exit(str(exc))
print("PASS Trivy scan for", image)
PY
GUEST
