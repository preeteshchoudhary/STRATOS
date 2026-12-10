#!/usr/bin/env bash
# Provision and exercise the runtime identity on the dedicated VM.
set -euo pipefail
cd "$(dirname "$0")/.."
image=$(awk '$1=="FROM" {print $2; exit}' sample-apps/http/Dockerfile)
[[ "$image" =~ ^cgr\.dev/chainguard/python@sha256:[0-9a-f]{64}$ ]]
multipass exec stratos-node-1 -- bash -se -- "$image" <<'GUEST'
set -euo pipefail
account=stratos-runtime
home=/var/lib/stratos-runtime
if ! id "$account" >/dev/null 2>&1; then
  sudo -n useradd --create-home --home-dir "$home" --shell /usr/sbin/nologin "$account"
fi
uid=$(id -u "$account")
[[ "$uid" -ne 0 && "$(getent passwd "$account" | cut -d: -f6)" == "$home" ]]
[[ "$(id -Gn "$account")" == "$account" ]]
for map in /etc/subuid /etc/subgid; do
  awk -F: -v name="$account" '$1==name && $3>=65536 {found=1} END{exit !found}' "$map" ||
    { echo "Missing subordinate ID range for $account in $map" >&2; exit 1; }
done
unit="user@$uid.service"
config="/etc/systemd/system/$unit.d/50-stratos-cgroup.conf"
sudo -n install -d -m 0755 "$(dirname "$config")"
settings=$(mktemp)
trap 'rm -f "$settings"' EXIT
printf '%s\n' '[Service]' 'Delegate=cpu cpuset io memory pids' > "$settings"
if ! sudo -n cmp -s "$settings" "$config"; then
  sudo -n install -m 0644 "$settings" "$config"
  sudo -n systemctl daemon-reload
fi
sudo -n loginctl enable-linger "$account"
sudo -n systemctl start "$unit"
run_dir="/run/user/$uid"
runtime() {
  sudo -n -H -u "$account" env XDG_RUNTIME_DIR="$run_dir" DBUS_SESSION_BUS_ADDRESS="unix:path=$run_dir/bus" "$@"
}
for attempt in {1..30}; do
  runtime test -S "$run_dir/bus" && break
  sleep 1
done
# Scope every Docker command to this account's daemon.
socket="$run_dir/docker.sock"
if ! runtime systemctl --user is-active --quiet docker.service; then
  runtime dockerd-rootless-setuptool.sh install
  runtime systemctl --user enable --now docker.service
fi
docker_user() { runtime docker --host "unix://$socket" "$@"; }
runtime test -S "$socket"
[[ "$(runtime stat -c %u "$socket")" == "$uid" ]]
docker_user info --format '{{json .}}' | python3 -c '
import json, sys
info=json.load(sys.stdin)
if not any("name=rootless" in x for x in info["SecurityOptions"]) or str(info["CgroupVersion"])!="2":
    sys.exit("Expected a rootless daemon with cgroup v2")
'
echo "PASS dedicated rootless Docker daemon"
docker_user run --rm --network none --read-only --user 65532:65532 --cap-drop ALL \
  --security-opt no-new-privileges --cpus 0.25 --memory 64m --memory-swap 64m --pids-limit 64 \
  --entrypoint python "$1" -I -c '
from pathlib import Path
import os
cg = Path("/sys/fs/cgroup")
quota, period = map(int, (cg / "cpu.max").read_text().split())
actual = {name: (cg / name).read_text().strip() for name in ("memory.max", "memory.swap.max", "pids.max")}
print("uid", os.getuid(), "cpu.max", quota, period, actual)
if os.getuid() != 65532 or 4*quota != period or actual != {"memory.max":"67108864", "memory.swap.max":"0", "pids.max":"64"}:
    raise SystemExit("Unexpected enforced limits")
'
echo "PASS rootless runtime enforced CPU, memory, swap and PID limits"
GUEST
