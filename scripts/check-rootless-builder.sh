#!/usr/bin/env bash
# Run a disposable offline build with the dedicated service identity.
set -euo pipefail
multipass exec stratos-node-1 -- bash -se <<'GUEST'
set -euo pipefail
account=stratos-builder
[[ "$(id -u "$account")" != 0 && "$(id -Gn "$account")" == "$account" ]]
# System accounts may have been created without subordinate IDs. Retain existing
# ranges and allocate an unused block only when the account has no mapping.
sudo -n flock /run/lock/stratos-subids.lock python3 - "$account" <<'PY'
from pathlib import Path
import pwd
import grp
import subprocess
import sys

name = sys.argv[1]
settings = {}
for line in Path("/etc/login.defs").read_text().splitlines():
    fields = line.partition("#")[0].split()
    if len(fields) == 2:
        settings[fields[0]] = fields[1]
args = []
for kind in ("uid", "gid"):
    rows = [line.split(":") for line in Path("/etc/sub" + kind).read_text().splitlines() if line.strip()]
    owner_ids = {name, str(pwd.getpwnam(name).pw_uid)}
    own = [int(n) for owner, _, n in rows if owner in owner_ids]
    if own:
        if max(own) < 65536:
            sys.exit("Existing subordinate " + kind + " range is too small; preserved")
        continue
    used = [(int(start), int(start) + int(n)) for _, start, n in rows]
    local = ([u.pw_uid for u in pwd.getpwall()] if kind == "uid" else [g.gr_gid for g in grp.getgrall()])
    used.extend((v, v+1) for v in local)
    prefix = "SUB_" + kind.upper() + "_"
    start = int(settings.get(prefix + "MIN", "100000"))
    limit = int(settings.get(prefix + "MAX", "600100000"))
    for lo, hi in sorted(used):
        if hi <= start:
            continue
        if start + 65536 <= lo:
            break
        start = hi
    if start + 65535 > limit:
        sys.exit("No available subordinate " + kind + " range")
    args.extend(["--add-sub" + kind + "s", f"{start}-{start+65535}"])
if args:
    subprocess.run(["usermod", *args, name], check=True)
PY
sudo -n systemd-run --quiet --pipe --wait --collect -p User="$account" \
  -p 'TemporaryFileSystem=/tmp:size=384M,mode=1777' -p MemoryMax=768M \
  -p TasksMax=512 -p RuntimeMaxSec=180 /bin/bash -se <<'BUILD'
set -euo pipefail
umask 077
export XDG_RUNTIME_DIR=/tmp/runtime
mkdir -m 700 "$XDG_RUNTIME_DIR" /tmp/context
socket="$XDG_RUNTIME_DIR/buildkitd.sock"
rootlesskit --net=none buildkitd --rootless --root /tmp/buildkit-state \
  --addr "unix://$socket" --oci-worker=true --containerd-worker=false \
  --oci-worker-snapshotter=native --oci-worker-binary /usr/local/bin/buildkit-runc >/tmp/daemon.log 2>&1 &
pid=$!
trap 'kill "$pid" 2>/dev/null || true; wait "$pid" 2>/dev/null || true' EXIT
ctl() { buildctl --addr "unix://$socket" "$@"; }
for attempt in {1..45}; do
  if [[ -S "$socket" ]] && ctl debug workers >/tmp/workers 2>/dev/null; then break; fi
  kill -0 "$pid" 2>/dev/null || break
  sleep 1
done
if [[ ! -S "$socket" ]] || ! ctl debug workers | grep -q 'linux/arm64'; then
  tail -30 /tmp/daemon.log >&2
  exit 1
fi
[[ "$(stat -c %u "$socket")" == "$(id -u)" ]]
printf '%s\n' 'FROM scratch' 'COPY probe /probe' >/tmp/context/Dockerfile
printf 'STRATOS rootless probe\n' >/tmp/context/probe
ctl build --frontend dockerfile.v0 --local context=/tmp/context --local dockerfile=/tmp/context \
  --opt force-network-mode=none --output type=local,dest=/tmp/output
cmp /tmp/context/probe /tmp/output/probe
echo "PASS stratos-builder rootless ARM64 BuildKit build and output verification"
BUILD
GUEST
