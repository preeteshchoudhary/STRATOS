#!/usr/bin/env bash
# Run on the Mac. Use the checkout that passed the VM acceptance run.
set -euo pipefail
checkout=${1:?supply the verified VM checkout path}
[[ "$checkout" =~ ^/home/ubuntu/stratos-build\.[[:alnum:]]+$ ]] || exit 2
cd "$(dirname "$0")/.."
multipass exec stratos-node-1 -- sudo -n apt-get install --no-remove -y uidmap dbus-user-session slirp4netns fuse-overlayfs python3-venv
multipass exec stratos-node-1 -- bash -se < scripts/rootless-provider.sh
multipass exec stratos-node-1 -- bash -se -- "$checkout" <<'GUEST'
set -euo pipefail
cd "$1"
test -f workers/requirements.txt
python3 -m venv .worker-venv
.worker-venv/bin/python -m pip install -r workers/requirements.txt
.worker-venv/bin/python -c 'import psycopg; print("Worker PostgreSQL driver", psycopg.__version__)'
sudo -n docker compose -f docker-compose.yml -f workers/local-db.yml up -d --build --wait api
echo "PASS private control plane and worker database started"
for name in buildkitd buildctl trivy syft cosign dockerd-rootless-setuptool.sh; do
  if path=$(command -v "$name"); then
    printf '%s found at %s\n' "$name" "$path"
  else
    printf '%s missing from VM operator PATH\n' "$name"
  fi
done
GUEST
multipass transfer workers/stratos_worker/preflight.py "stratos-node-1:$checkout/workers/stratos_worker/preflight.py"
