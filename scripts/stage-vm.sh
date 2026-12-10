#!/usr/bin/env bash
# Run from a Mac shell with access to the dedicated Multipass instance.
set -euo pipefail
cd "$(dirname "$0")/.."
vm=stratos-node-1
guest() { multipass exec "$vm" -- "$@"; }
guest sudo docker info --format '{{.ServerVersion}}'
guest sudo docker compose version
guest sudo docker buildx version
guest sudo docker buildx inspect --bootstrap
# Export a real BuildKit result using a scratch base and no external image.
guest bash -se <<'BUILD'
set -euo pipefail
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT
mkdir "$scratch/context"
printf '%s\n' 'FROM scratch' 'COPY probe /probe' > "$scratch/context/Dockerfile"
printf '%s\n' stratos-buildkit > "$scratch/context/probe"
sudo docker buildx build --network=none --output "type=tar,dest=$scratch/result.tar" "$scratch/context"
tar -xOf "$scratch/result.tar" probe | cmp "$scratch/context/probe" -
echo "PASS BuildKit scratch image build and exported contents"
BUILD
guest git --version
dest=$(guest mktemp -d /home/ubuntu/stratos-build.XXXXXXXX)
echo "VM checkout: $dest"
COPYFILE_DISABLE=1 tar --no-xattrs --exclude='.git' --exclude='.DS_Store' --exclude='.venv' --exclude='__pycache__' --exclude='*.pyc' -cf - \
  Makefile README.md docker-compose.yml control-plane docs infrastructure proto sample-apps scripts tests workers |
  guest tar -xf - -C "$dest"
guest bash -se -- "$dest" <<'GUEST'
set -euo pipefail
cd "$1"
sudo apt-get install -y apache2-utils openssl make curl
export STRATOS_REGISTRY_STATE="$HOME/.stratos-registry"
if [[ ! -d "$STRATOS_REGISTRY_STATE" ]]; then
  python3 infrastructure/registry/init.py "$STRATOS_REGISTRY_STATE"
fi
sudo env STRATOS_REGISTRY_STATE="$STRATOS_REGISTRY_STATE" docker compose -f infrastructure/registry/compose.yml up -d
for attempt in $(seq 1 30); do
  if curl --silent --cacert "$STRATOS_REGISTRY_STATE/ca.crt" -o /dev/null https://127.0.0.1:5443/v2/; then break; fi
  sleep 1
done
python3 infrastructure/registry/check.py "$STRATOS_REGISTRY_STATE"
# The tests run as ubuntu. Only Docker CLI calls need guest sudo.
wrappers=$(mktemp -d)
trap 'rm -f "$wrappers/docker"; rmdir "$wrappers"' EXIT
printf '%s\n' '#!/bin/sh' 'exec sudo -n env STRATOS_PORT="${STRATOS_PORT:-0}" /usr/bin/docker "$@"' > "$wrappers/docker"
chmod 700 "$wrappers/docker"
PATH="$wrappers:$PATH" make verify
GUEST
