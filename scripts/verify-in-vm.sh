#!/usr/bin/env bash
# Stage source only and verify with a disposable Compose project on the lab VM.
set -euo pipefail
cd "$(dirname "$0")/.."
vm=stratos-node-1
worker_python=${1:-}
mkdir -p .stratos-results
log=$(mktemp .stratos-results/vm-verify.XXXXXXXX)
echo "Verification log: $log"

COPYFILE_DISABLE=1 tar --format ustar --exclude='__pycache__' --exclude='.venv' -cf - \
  Makefile docker-compose.yml control-plane infrastructure scripts tests workers sample-apps verification |
  multipass exec "$vm" -- bash -c '
    set -euo pipefail
    checkout=$(mktemp -d /tmp/stratos-qualification.XXXXXXXX)
    tar -xf - -C "$checkout"
    mkdir "$checkout/bin"
    cat > "$checkout/bin/docker" <<\DOCKER
#!/bin/sh
exec sudo -n env STRATOS_PORT="${STRATOS_PORT:-0}" STRATOS_DB_PORT="${STRATOS_DB_PORT:-0}" STRATOS_GITHUB_WEBHOOK_SECRET="${STRATOS_GITHUB_WEBHOOK_SECRET:-}" /usr/bin/docker "$@"
DOCKER
    chmod 700 "$checkout/bin/docker"
    cd "$checkout"
    export PATH="$checkout/bin:$PATH"
    if [[ -n "$1" ]]; then
      "$1" -c "import psycopg"
      STRATOS_VERIFY_WORKER_WAKE=1 "$1" scripts/verify.py
    else
      make verify
    fi
  ' verify-in-vm "$worker_python" 2>&1 | tee "$log"
