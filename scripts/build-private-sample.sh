#!/usr/bin/env bash
# Run the reviewed sample through the real artifact-building worker in the staging VM.
set -euo pipefail
cd "$(dirname "$0")/.."
guest() { multipass exec stratos-node-1 -- "$@"; }
base=$(awk '$1=="FROM" {print $2;exit}' sample-apps/http/Dockerfile)
[[ "$base" =~ ^cgr\.dev/chainguard/python@sha256:[0-9a-f]{64}$ ]]
if [[ $# -gt 0 ]]; then bash scripts/authorize-sample.sh "$@"; fi
guest sudo -n apt-get install --no-remove -y socat
builder() { guest sudo -n -H -u stratos-builder -- "$@"; }
src=$(builder sh -ec 'umask 077; mktemp -d "$HOME/build-worker.XXXXXXXX"')
trap 'builder rm -rf -- "$src"' EXIT
COPYFILE_DISABLE=1 tar --no-xattrs --exclude='__pycache__' -C workers -cf - stratos_worker |
  builder tar -xf - -C "$src"
guest sudo -n systemd-run --quiet --pipe --wait --collect -p User=stratos-builder \
  -p 'TemporaryFileSystem=/tmp:size=4G,mode=1777' -p MemoryMax=5G -p CPUQuota=200% \
  -p TasksMax=1024 -p RuntimeMaxSec=1800 /bin/bash -se -- "$src" "$base" < scripts/run-builder-in-vm.sh
