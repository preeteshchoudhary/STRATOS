#!/usr/bin/env bash
# Run on the trusted Mac holding the GitHub App key.
set -euo pipefail
cd "$(dirname "$0")/.."
vm=stratos-node-1
account=stratos-builder
step=connect
guest() {
  python3 -c '
import subprocess, sys
limit = int(sys.argv[1])
try:
    result = subprocess.run(sys.argv[3:], timeout=limit,
                            stdin=subprocess.DEVNULL if sys.stdin.isatty() else None)
except subprocess.TimeoutExpired:
    sys.exit(f"Multipass timed out after {limit}s during {sys.argv[2]}")
sys.exit(result.returncode)
' "${guest_limit:-45}" "$step" multipass exec "$vm" -- "$@"
}
progress() { step=$1; printf 'STRATOS: %s\n' "$step" >&2; }
fail() { printf '%s\n' "$*" >&2; exit 1; }
if [[ $# == 2 ]]; then
  client=$1
  pem=$2
elif [[ $# == 0 ]]; then
  read -r -p 'GitHub App client ID: ' client || fail 'Missing GitHub App client ID.'
  [[ -n "$client" ]] || fail 'GitHub App client ID was empty.'
  read -r -p 'Absolute path of the GitHub App PEM file on this Mac: ' pem || fail 'Missing PEM path.'
else
  fail 'Usage: bash scripts/authorize-sample.sh [CLIENT_ID ABSOLUTE_PEM_PATH]'
fi
[[ -n "$client" ]] || fail 'GitHub App client ID was empty.'
[[ "$pem" == /* && -f "$pem" && -r "$pem" ]] || fail 'Expected an absolute path to a readable PEM file.'
guest true </dev/null || fail "Could not reach $vm through Multipass."
umask 077
scratch=$(mktemp -d)
trap 'rm -f "$scratch/token"; rmdir "$scratch"' EXIT
python3 scripts/issue-sample-token.py "$client" "$pem" "$scratch/token"
progress "prepare builder account"
if guest sh -ec 'if id "$1" >/dev/null 2>&1; then exit 0; else exit 42; fi' sh "$account"; then
  :
elif [[ $? == 42 ]]; then
  guest sudo -n useradd --system --create-home --home-dir /var/lib/stratos-builder --shell /usr/sbin/nologin "$account"
else
  fail "Builder account lookup failed."
fi
# Refuse to deliver the credential to a privileged or Docker-enabled account.
guest sudo -n -u "$account" sh -ec 'test "$(id -u)" -ne 0; for group in $(id -Gn); do case "$group" in root|sudo|docker|lxd|incus-admin) exit 1;; esac; done'
as_builder() { guest sudo -n -H -u "$account" -- "$@"; }
progress "create private builder workspace"
work=$(as_builder sh -ec 'umask 077; mktemp -d "$HOME/source-check.XXXXXXXX"')
trap 'rm -f "$scratch/token"; rmdir "$scratch"; as_builder rm -rf -- "$work"' EXIT
progress "transfer source-check files"
COPYFILE_DISABLE=1 tar --no-xattrs -C workers -cf - stratos_worker/{__init__,source,process,git_credential}.py |
  as_builder tar -xf - -C "$work"
# Stage the token privately and publish it to the worker only after the fetch succeeds.
progress "stage read-only credential"
as_builder sh -ec 'umask 077; cat > "$1/token"' sh "$work" < "$scratch/token"
progress "fetch reviewed commit from GitHub"
guest_limit=150 as_builder sh -ec 'cd "$1"; export PYTHONPATH="$PWD" STRATOS_GIT_TOKEN_FILE="$PWD/token"
  export STRATOS_GIT_REPOSITORY=preeteshchoudhary/stratos-sample-app
  python3 -' sh "$work" <<'PY'
import os
from pathlib import Path
from stratos_worker.source import fetch
commit = "eef2e1277e3ca19467c703e69df8391ec1910b53"
_, digest = fetch(Path.cwd(), os.environ["STRATOS_GIT_REPOSITORY"], commit)
print("PASS builder fetched reviewed commit", commit, "context SHA-256", digest)
PY
progress "install verified credential"
as_builder sh -ec 'umask 077; mkdir -p "$HOME/.stratos-source"; chmod 700 "$HOME/.stratos-source"
  mv -f "$1/token" "$HOME/.stratos-source/token"; printf "STRATOS_GIT_TOKEN_FILE=%s/.stratos-source/token\n" "$HOME"' sh "$work"
