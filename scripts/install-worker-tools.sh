#!/usr/bin/env bash
# Run on the Mac. All installation and version checks run inside the dedicated VM.
set -euo pipefail
cd "$(dirname "$0")/.."
guest() { multipass exec stratos-node-1 -- "$@"; }
guest bash -se < scripts/rootless-provider.sh
guest python3 - < scripts/install-worker-tools.py
guest bash -se <<'GUEST'
set -euo pipefail
buildkitd --version
buildctl --version
trivy --version
syft version
cosign version
command -v dockerd-rootless-setuptool.sh
sh -n "$(command -v dockerd-rootless-setuptool.sh)"
echo 'PASS ARM64 worker tools installed and executable'
GUEST
