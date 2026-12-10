#!/usr/bin/env bash
# Exercise rolling replacement with temporary replicas from a previously verified image.
set -euo pipefail
cd "$(dirname "$0")/.."
deployment=${1:?Supply a READY deployment UUID}
[[ "$deployment" =~ ^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$ ]]
restart=${2:-}
[[ -z "$restart" || "$restart" == --restart ]]
guest() { multipass exec stratos-node-1 -- "$@"; }
work=$(guest mktemp -d /tmp/stratos-rolling.XXXXXXXX)
local_work=
cleanup_stage() {
  if [[ -n "$local_work" ]]; then rm -rf -- "$local_work"; fi
  guest sudo -n rm -rf -- "$work"
}
trap cleanup_stage EXIT
local_work=$(mktemp -d)
mkdir -p .stratos-results
log=$(mktemp "$PWD/.stratos-results/rolling-runtime.XXXXXXXX")
echo "Mac evidence: $log"

cat > "$local_work/rolling.sh" <<'VM'
set -euo pipefail
umask 077
work=$1
deployment=$2
restart=$3
cd /home/ubuntu/stratos-build.De2WObLF
exec 9>"$HOME/.stratos-api-acceptance.lock"
flock -n 9
router_unit=
route_dir=
exec_dir=
fixture_ready=0
sample_pid=
runtime_uid=$(id -u stratos-runtime)
as_runtime() {
  sudo -n systemd-run --quiet --wait --pipe --collect \
    -p User=stratos-runtime -p SupplementaryGroups=stratos-route-io \
    -p RuntimeMaxSec=480 /usr/bin/env \
    "PYTHONPATH=$work/workers" "STRATOS_DOCKER_SOCKET=/run/user/$runtime_uid/docker.sock" \
    STRATOS_REGISTRY=127.0.0.1:5443/stratos STRATOS_VERIFY_KEY=/etc/stratos/worker-trust/builder.pub \
    /bin/bash -ec '
      export DOCKER_CONFIG="$HOME/.stratos-registry"
      export SSL_CERT_FILE="$DOCKER_CONFIG/ca.crt"
      export STRATOS_NODE_STATE="$HOME/.stratos-node"
      cd "$HOME"
      exec python3 -u -m stratos_worker.rolling_acceptance "$@"
    ' sh "$@"
}
cleanup() {
  local status=$?
  if [[ -n "$sample_pid" ]]; then kill "$sample_pid" 2>/dev/null || true; fi
  if [[ -n "$router_unit" ]] && sudo -n systemctl is-active --quiet "$router_unit"; then
    if ! sudo -n systemctl stop "$router_unit"; then
      echo "Failed to stop $router_unit. Preserving test router assets and replicas" >&2
      exit 1
    fi
  fi
  if (( fixture_ready )); then
    echo 'Cleaning up temporary rolling replicas'
    as_runtime "$work/jobs.json" "$route_dir" --cleanup </dev/null || status=1
  fi
  if [[ -n "$route_dir" ]]; then sudo -n rm -rf -- "$route_dir" || status=1; fi
  if [[ -n "$exec_dir" ]]; then sudo -n rm -rf -- "$exec_dir" || status=1; fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
getent group stratos-route-io >/dev/null
[[ "$(id -u stratos-router)" != 0 && "$(id -Gn stratos-router)" == stratos-router ]]
sudo -n docker compose -f docker-compose.yml -f workers/local-db.yml exec -T postgres \
  psql -XAt -v ON_ERROR_STOP=1 -v deployment="$deployment" -U stratos_owner -d stratos \
  > "$work/jobs.json" <<'SQL'
SELECT jsonb_build_object(
    'node', reservation.node_id,
    'releases', jsonb_build_array(gen_random_uuid(), gen_random_uuid()),
    'spec', jsonb_build_object(
        'tenant_id', release.tenant_id, 'project_id', release.project_id, 'image_ref', release.image_ref,
        'cpu_millis', release.cpu_millis, 'memory_mib', release.memory_mib, 'replicas', release.replicas
    )
)
FROM deployments release
JOIN node_reservations reservation ON reservation.deployment_id=release.id
WHERE release.id=:'deployment'::uuid AND release.state='READY'
  AND release.replicas>=2 AND release.image_ref IS NOT NULL;
SQL
if [[ ! -s "$work/jobs.json" ]]; then
  echo 'Expected a verified READY release with at least two replicas' >&2
  exit 1
fi
chmod 0711 "$work"
# Multipass extraction can leave staged source readable only by the VM operator.
sudo -n chown -R stratos-runtime:stratos-runtime "$work/workers"
sudo -n -H -u stratos-runtime python3 -I - "$work/workers" <<'IMPORT'
import sys
sys.path.insert(0, sys.argv[1])
import stratos_worker.rolling_acceptance
IMPORT
echo 'PASS runtime account can import the rolling acceptance runner'
sudo -n chgrp stratos-route-io "$work/jobs.json"
chmod 0640 "$work/jobs.json"

sudo -n docker build --target routing-binary --output "type=local,dest=$work" "$work/control-plane" </dev/null
route_dir=$(sudo -n mktemp -d /run/stratos-rolling.XXXXXXXX)
sudo -n chmod 0755 "$route_dir"
sudo -n install -d -m 2750 -o stratos-runtime -g stratos-route-io "$route_dir/snapshots"
sudo -n install -d -m 2750 -o stratos-router -g stratos-route-io "$route_dir/ack"
sudo -n install -d -m 0755 /usr/local/libexec
exec_dir=$(sudo -n mktemp -d /usr/local/libexec/stratos-rolling.XXXXXXXX)
sudo -n chmod 0755 "$exec_dir"
sudo -n install -m 0755 "$work/stratos-router" "$exec_dir/router"
sudo -n install -m 0640 -o stratos-runtime -g stratos-route-io /dev/null "$route_dir/snapshots/routes.json"
printf '%s\n' '{"version":1,"routes":[],"publication":"00000000000000000000000000000001"}' |
  sudo -n -u stratos-runtime tee "$route_dir/snapshots/routes.json" >/dev/null
unit="stratos-rolling-$$.service"
echo 'Starting isolated loopback router'
sudo -n systemd-run --quiet --collect --unit="$unit" -p User=stratos-router \
  -p SupplementaryGroups=stratos-route-io -p NoNewPrivileges=yes -p ProtectSystem=strict \
  -p ProtectHome=yes -p PrivateDevices=yes -p "ReadWritePaths=$route_dir/ack" \
  -p RuntimeMaxSec=600 "$exec_dir/router" -listen 127.0.0.1:0 -liveness-path /health \
  -routes "$route_dir/snapshots/routes.json" -ack "$route_dir/ack/routes.json"
router_unit=$unit
port=
for attempt in {1..20}; do
  port=$(sudo -n journalctl -u "$router_unit" -o cat --no-pager |
         sed -n 's/.*private router listening on 127[.]0[.]0[.]1:\([0-9][0-9]*\)$/\1/p')
  if [[ "$port" =~ ^[0-9]+$ ]]; then break; fi
  sleep 1
done
if [[ ! "$port" =~ ^[0-9]+$ ]]; then
  sudo -n journalctl -u "$router_unit" -o cat --no-pager >&2
  exit 1
fi
echo 'Starting rolling workload as the rootless runtime account'
fixture_ready=1
if [[ "$restart" != --restart ]]; then
  as_runtime "$work/jobs.json" "$route_dir" "$port" </dev/null
  exit 0
fi
# Probe independently of the runtime process so the monitoring survives its exit.
(
  url="http://127.0.0.1:$port/version"
  until curl -fsS --max-time 3 -H 'Host: rolling.stratos.test' "$url" >/dev/null 2>&1; do sleep 0.2; done
  touch "$work/traffic-started"
  while true; do
    if ! curl -fsS --max-time 3 -H 'Host: rolling.stratos.test' "$url" >/dev/null; then
      touch "$work/traffic-failed"
    fi
    sleep 0.2
  done
) </dev/null &
sample_pid=$!
if as_runtime "$work/jobs.json" "$route_dir" "$port" --interrupt </dev/null; then
  echo 'Rolling controller unexpectedly exited successfully before resume' >&2
  exit 1
fi
sudo -n test -s "$route_dir/snapshots/interrupted.json"
as_runtime "$work/jobs.json" "$route_dir" "$port" --resume </dev/null
kill "$sample_pid"
wait "$sample_pid" || true
sample_pid=
if [[ ! -e "$work/traffic-started" || -e "$work/traffic-failed" ]]; then
  echo 'Independent traffic sampling failed across controller restart' >&2
  exit 1
fi
echo 'PASS sampled HTTP traffic stayed available across controller restart'
VM
bash -n "$local_work/rolling.sh"
{
  COPYFILE_DISABLE=1 tar --no-xattrs --no-fflags --exclude='__pycache__' -cf - \
    control-plane workers -C "$local_work" rolling.sh | guest tar -xf - -C "$work"
  guest bash "$work/rolling.sh" "$work" "$deployment" "$restart" </dev/null
} 2>&1 | tee "$log"
