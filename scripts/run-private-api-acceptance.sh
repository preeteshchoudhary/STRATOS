#!/usr/bin/env bash
# Launch both worker stages against the existing verified Compose stack.
set -euo pipefail
cd "$(dirname "$0")/.."
guest() { multipass exec stratos-node-1 -- "$@"; }
checkout=/home/ubuntu/stratos-build.De2WObLF
mode=ready
rolling_api=0
wait_for_expiry=0
case "${1:-}" in
  --rejected-source) mode=source; shift ;;
  --wrong-key) mode=signature; shift ;;
  --routing) mode=routing; shift ;;
  --rolling-api) mode=routing; rolling_api=1; shift ;;
esac
resume_project=
resume_blue=
resume_green=
resume_cpu=
if [[ "$mode" == routing && "${1:-}" == --resume ]]; then
  resume_project=${2:?Supply the acceptance project UUID}
  resume_blue=${3:?Supply the acknowledged blue deployment UUID}
  uuid_pattern='^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$'
  [[ "$resume_project" =~ $uuid_pattern && "$resume_blue" =~ $uuid_pattern ]]
  shift 3
  if (( rolling_api )); then
    resume_green=${1:?Supply the published rolling candidate UUID}
    [[ "$resume_green" =~ $uuid_pattern ]]
    shift
    if [[ "${1:-}" == --cpu-millis ]]; then
      resume_cpu=${2:?Supply the new node CPU allocation}
      [[ "$resume_cpu" =~ ^[1-9][0-9]{0,6}$ ]]
      shift 2
    fi
    (( $# == 0 ))
  fi
fi
use_saved_source=0
if [[ "$mode" == routing && "${1:-}" == --saved-source ]]; then
  (( $# == 1 )) || { echo 'Use --saved-source without GitHub App arguments' >&2; exit 2; }
  use_saved_source=1
  shift
fi
if [[ "$mode" == source ]]; then
  if [[ "${1:-}" == --wait-for-expiry ]]; then wait_for_expiry=1; shift; fi
  if (( $# )); then echo 'Use --rejected-source before renewing the saved token' >&2; exit 2; fi
elif (( use_saved_source == 0 )) && [[ -z "$resume_green" ]]; then
  bash scripts/authorize-sample.sh "$@"
fi
base=$(awk '$1=="FROM" {print $2;exit}' sample-apps/http/Dockerfile)
[[ "$base" =~ ^cgr\.dev/chainguard/python@sha256:[0-9a-f]{64}$ ]]
stage=$(guest mktemp -d /home/ubuntu/stratos-api.XXXXXXXX)
local_work=
cleanup_stage() {
  if [[ -n "$local_work" ]]; then rm -rf -- "$local_work"; fi
  guest rm -rf -- "$stage"
}
trap cleanup_stage EXIT
local_work=$(mktemp -d)
sources=(control-plane workers/stratos_worker workers/requirements.txt scripts/enroll-worker.py scripts/run-builder-in-vm.sh)
mkdir -p .stratos-results
log=$(mktemp "$PWD/.stratos-results/api-deployment.XXXXXXXX")
echo "Mac evidence: $log"
# Transfer the guest script in a bounded tar stream, like the other source files.
# Remote tee would need to wait for the Multipass stdin stream to reach EOF.
cat > "$local_work/acceptance.sh" <<'VM'
set -euo pipefail
umask 077
checkout=$1
stage=$2
base=$3
mode=$4
wait_for_expiry=$5
resume_project=$6
resume_blue=$7
rolling_api=$8
resume_green=$9
resume_cpu=${10}
slug="sample-$(date +%s)-$$"
runtime_host="$slug.stratos.test"
cd "$checkout"
exec 9>"$HOME/.stratos-api-acceptance.lock"
flock -n 9
compose=(sudo -n docker compose -f docker-compose.yml -f workers/local-db.yml)
operator() {
  # The guest shell reads the runner from stdin. Keep Compose from consuming it.
  timeout 60s "${compose[@]}" run --rm -T --no-deps operator "$@" </dev/null
}
sql() {
  "${compose[@]}" exec -T postgres psql -XAt -v ON_ERROR_STOP=1 -U stratos_owner -d stratos "$@"
}
as_user() { sudo -n -H -u "$@"; }
declare -a units=()
token_id=
negative_key=
route_dir=
router_exec_dir=
traffic_pid=
api_container=
api_port=8080
reset_rolling=0
cleanup() {
  status=$?
  if [[ -n "$traffic_pid" ]]; then kill "$traffic_pid" 2>/dev/null || true; fi
  for unit in "${units[@]}"; do sudo -n systemctl stop "$unit" || true; done
  if (( reset_rolling )); then
    sql -c "UPDATE execution_nodes SET rolling_ready=false WHERE id='$node'" </dev/null || status=1
  fi
  if [[ -n "$api_container" ]]; then
    sudo -n docker stop "$api_container" >/dev/null || status=1
  fi
  if [[ -n "$negative_key" ]]; then
    as_user stratos-runtime rm -f -- "$negative_key" || status=1
  fi
  if [[ -n "$token_id" ]]; then operator revoke-token "$token_id" >/dev/null || status=1; fi
  if [[ -n "$route_dir" ]]; then sudo -n rm -rf -- "$route_dir" || status=1; fi
  if [[ -n "$router_exec_dir" ]]; then sudo -n rm -rf -- "$router_exec_dir" || status=1; fi
  exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
curl -fsS --max-time 5 http://127.0.0.1:8080/readyz -o /dev/null
if [[ "$mode" == source ]]; then
  as_user stratos-builder python3 -u -c '
import http.client
from pathlib import Path
import sys
import time

path = Path.home() / ".stratos-source/token"
token = path.read_text().strip()
deadline = time.monotonic() + (3900 if sys.argv[1] == "1" else 0)
while True:
    if path.read_text().strip() != token:
        raise SystemExit("Saved GitHub credential changed during the expiry check")
    conn = http.client.HTTPSConnection("api.github.com", timeout=15)
    try:
        conn.request("GET", "/installation/repositories", headers={
            "Authorization": "Bearer " + token, "User-Agent": "stratos-acceptance",
            "Accept": "application/vnd.github+json",
        })
        status = conn.getresponse().status
    finally:
        conn.close()
    if status == 401:
        print("PASS GitHub rejected saved installation credential with HTTP 401")
        break
    if status != 200 or time.monotonic() >= deadline:
        raise SystemExit(f"Expected GitHub HTTP 401 for saved credential, received HTTP {status}")
    print("GitHub credential still valid. Checking again in up to 60 seconds.")
    time.sleep(min(60, max(0, deadline - time.monotonic())))
' "$wait_for_expiry"
fi
workdirs=()
node=76f87b7c-390b-4158-a1d1-38e555ebfc6c
for role in build runtime; do
  account=stratos-runtime
  extra=(--node-id "$node" --cpu-millis 3000 --memory-mib 4096)
  if [[ "$role" == build ]]; then account=stratos-builder; extra=(); fi
  dir=$(getent passwd "$account" | cut -d: -f6)
  test -n "$dir"
  as_user "$account" install -d -m 0700 "$dir/.stratos-db" "$dir/.stratos-api"
  credential="$dir/.stratos-db/$role.pgpass"
  if ! as_user "$account" test -f "$credential"; then
    sudo -n python3 "$stage/scripts/enroll-worker.py" "$role" --credential-file "$stage/$role.pgpass" "${extra[@]}"
    sudo -n install -m 0600 -o "$account" -g "$account" "$stage/$role.pgpass" "$credential"
    sudo -n rm -- "$stage/$role.pgpass"
  fi
  as_user "$account" test -s "$credential"
  tar -C "$stage" -cf - workers scripts/run-builder-in-vm.sh |
    as_user "$account" tar -xf - -C "$dir/.stratos-api"
  as_user "$account" python3 -m venv "$dir/.stratos-venv"
  as_user "$account" "$dir/.stratos-venv/bin/pip" install --disable-pip-version-check -r "$dir/.stratos-api/workers/requirements.txt"
  workdirs+=("$dir")
done
echo 'PASS worker code staged and database credentials installed'
# Docker's daemon needs registry trust independently of the runtime CLI tools.
registry_ca="$HOME/.stratos-registry/ca.crt"
cert_dir=/etc/docker/certs.d/127.0.0.1:5443
sudo -n install -d -m 0755 "$cert_dir"
if sudo -n test -e "$cert_dir/ca.crt"; then
  sudo -n cmp "$registry_ca" "$cert_dir/ca.crt"
else
  sudo -n install -m 0644 "$registry_ca" "$cert_dir/ca.crt"
fi
builder=${workdirs[0]}
runtime=${workdirs[1]}
runtime_uid=$(id -u stratos-runtime)
verify_key=/etc/stratos/worker-trust/builder.pub
build_unit="stratos-api-builder-$$.service"
runtime_unit="stratos-api-runtime-$$.service"
runtime_properties=()
cat > "$stage/acceptance-compose.yml" <<'YAML'
services:
  migrate:
    image: stratos-api-acceptance:local
  operator:
    image: stratos-api-acceptance:local
  api:
    image: stratos-api-acceptance:local
YAML
sudo -n docker build -t stratos-api-acceptance:local "$stage/control-plane" </dev/null
compose+=(-f "$stage/acceptance-compose.yml")
"${compose[@]}" run --rm -T --no-deps migrate </dev/null
if [[ "$mode" == routing ]]; then
  if [[ -n "$resume_green" ]]; then
    runtime_host=$(sql -v project="$resume_project" -v blue="$resume_blue" -v green="$resume_green" -v node="$node" <<'SQL'
SELECT route.hostname
FROM private_project_routes route
JOIN deployment_heads head USING (tenant_id, project_id)
JOIN rolling_release_requests rolling ON rolling.deployment_id=head.deployment_id
JOIN deployments base ON base.id=rolling.base_deployment_id
JOIN deployments candidate ON candidate.id=rolling.deployment_id
JOIN deployment_jobs job ON job.deployment_id=candidate.id AND job.stage='runtime'
JOIN execution_nodes n ON n.id=rolling.node_id
JOIN node_reservations base_slot ON base_slot.deployment_id=base.id AND base_slot.node_id=n.id
WHERE route.project_id=:'project'::uuid AND route.node_id=:'node'::uuid
  AND n.id=route.node_id AND n.enabled AND NOT n.draining AND NOT n.rolling_ready
  AND route.active_deployment_id=base.id AND base.id=:'blue'::uuid AND base.state='READY'
  AND candidate.id=:'green'::uuid AND candidate.state='IMAGE_PUBLISHED'
  AND job.status='pending' AND job.attempts=0 AND base_slot.cleanup_token IS NULL
  AND NOT EXISTS (SELECT 1 FROM node_reservations WHERE deployment_id=candidate.id);
SQL
)
    if [[ ! "$runtime_host" =~ ^sample-[0-9]+-[0-9]+[.]stratos[.]test$ ]]; then
      echo 'Cannot resume: expected an untouched published candidate and its acknowledged acceptance base' >&2
      exit 1
    fi
    if [[ -n "$resume_cpu" ]]; then
      daemon_cpus=$(as_user stratos-runtime docker --host "unix:///run/user/$runtime_uid/docker.sock" info --format '{{.NCPU}}' </dev/null)
      [[ "$daemon_cpus" =~ ^[1-9][0-9]*$ ]]
      if (( resume_cpu >= daemon_cpus * 1000 )); then
        echo 'Node CPU allocation must leave headroom below the runtime daemon capacity' >&2
        exit 1
      fi
      allocation=$(sql -q -c "UPDATE execution_nodes SET cpu_millis=$resume_cpu
        WHERE id='$node' AND enabled AND NOT draining AND cpu_millis<=$resume_cpu
        RETURNING cpu_millis" </dev/null)
      [[ "$allocation" == "$resume_cpu" ]]
      echo "Set node CPU allocation to $allocation mCPU (runtime daemon reports $((daemon_cpus * 1000)) mCPU)"
    fi
  elif (( rolling_api )); then
    api_container=$("${compose[@]}" run --rm -d --no-deps -p 127.0.0.1::8080 api </dev/null)
    [[ "$api_container" =~ ^[a-f0-9]{64}$ ]]
    api_address=$(sudo -n docker port "$api_container" 8080/tcp </dev/null)
    [[ "$api_address" =~ ^127[.]0[.]0[.]1:([0-9]+)$ ]]
    api_port=${BASH_REMATCH[1]}
    for attempt in {1..30}; do
      if curl -fsS --max-time 2 "http://127.0.0.1:$api_port/readyz" -o /dev/null; then break; fi
      sleep 1
    done
    curl -fsS --max-time 2 "http://127.0.0.1:$api_port/readyz" -o /dev/null
    echo 'PASS temporary rolling API is ready on VM loopback'
  fi
  sudo -n docker build --target routing-binary --output "type=local,dest=$stage" "$stage/control-plane" </dev/null

  getent group stratos-route-io >/dev/null || sudo -n groupadd --system stratos-route-io
  id stratos-router >/dev/null 2>&1 || sudo -n useradd --system --user-group \
    --no-create-home --shell /usr/sbin/nologin stratos-router
  [[ "$(id -u stratos-router)" != 0 && "$(id -Gn stratos-router)" == stratos-router ]]
  route_dir=$(sudo -n mktemp -d /run/stratos-routing.XXXXXXXX)
  sudo -n chmod 0755 "$route_dir"
  # Keep executable code off /run, which may be mounted noexec.
  sudo -n install -d -m 0755 /usr/local/libexec
  router_exec_dir=$(sudo -n mktemp -d /usr/local/libexec/stratos-routing.XXXXXXXX)
  sudo -n chmod 0755 "$router_exec_dir"
  sudo -n install -m 0755 "$stage/stratos-router" "$router_exec_dir/router"
  if ! as_user stratos-router test -x "$router_exec_dir/router"; then
    echo "Dedicated router account cannot execute $router_exec_dir/router" >&2
    exit 1
  fi
  sudo -n install -d -m 2750 -o stratos-runtime -g stratos-route-io "$route_dir/snapshots"
  sudo -n install -d -m 2750 -o stratos-router -g stratos-route-io "$route_dir/ack"
  runtime_properties=(-p SupplementaryGroups=stratos-route-io)
fi
if [[ -z "$resume_green" ]]; then
units+=("$build_unit")
sudo -n systemd-run --quiet --collect --unit="$build_unit" -p User=stratos-builder \
  -p "WorkingDirectory=$builder" -p 'TemporaryFileSystem=/tmp:size=4G,mode=1777' \
  -p MemoryMax=5G -p CPUQuota=200% -p TasksMax=1024 -p RuntimeMaxSec=2700 \
  /bin/bash "$builder/.stratos-api/scripts/run-builder-in-vm.sh" "$builder/.stratos-api/workers" "$base" worker
fi
if [[ "$mode" == signature ]]; then
  negative_key=$(as_user stratos-runtime mktemp "$runtime/.stratos-api/wrong-key.XXXXXXXX")
  openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:P-256 |
    as_user stratos-runtime openssl pkey -pubout -out "$negative_key"
  verify_key=$negative_key
fi
cat > "$stage/runtime.sh" <<'RUNTIME'
set -euo pipefail
export PGHOST=127.0.0.1 PGPORT=55432 PGDATABASE=stratos
export PGPASSFILE="$HOME/.stratos-db/runtime.pgpass"
PGUSER=$(cut -d: -f4 "$PGPASSFILE")
export PGUSER
export PYTHONPATH="$HOME/.stratos-api/workers" STRATOS_NODE_ID="$1"
export STRATOS_NODE_STATE="$HOME/.stratos-node"
export STRATOS_REGISTRY=127.0.0.1:5443/stratos
export STRATOS_VERIFY_KEY="$2"
if [[ "$4" == 1 ]]; then
  export STRATOS_ROLLING_WORKER=1 STRATOS_ROUTE_HOST="$5"
fi
if [[ -n "$3" ]]; then
  export STRATOS_ROUTE_FILE="$3/snapshots/routes.json"
  export STRATOS_ROUTE_ACK_FILE="$3/ack/routes.json"
fi
export STRATOS_DOCKER_SOCKET="/run/user/$(id -u)/docker.sock"
export DOCKER_CONFIG="$HOME/.stratos-registry"
export SSL_CERT_FILE="$DOCKER_CONFIG/ca.crt"
python="$HOME/.stratos-venv/bin/python"
"$python" -m stratos_worker.worker runtime --check
exec "$python" -m stratos_worker.worker runtime
RUNTIME
sudo -n install -m 0600 -o stratos-runtime -g stratos-runtime "$stage/runtime.sh" "$runtime/.stratos-api/runtime.sh"
worker_start=$(sql -c "SELECT extract(epoch FROM clock_timestamp())" </dev/null)
[[ "$worker_start" =~ ^[0-9]+([.][0-9]+)?$ ]]
units+=("$runtime_unit")
sudo -n systemd-run --quiet --collect --unit="$runtime_unit" -p User=stratos-runtime \
  -p "WorkingDirectory=$runtime" -p RuntimeMaxSec=2700 "${runtime_properties[@]}" \
  /bin/bash "$runtime/.stratos-api/runtime.sh" "$node" "$verify_key" "$route_dir" "$rolling_api" "$runtime_host"
wait_worker() {
  for attempt in {1..150}; do
    if ! sudo -n systemctl is-active --quiet "$1"; then break; fi
    if sudo -n journalctl -u "$1" -o cat --no-pager | awk -v line="$2 local dependencies and database role verified" '$0 == line {found=1} END {exit !found}'; then
      echo "PASS $2 worker preflight"
      return
    fi
    sleep 1
  done
  echo "Worker preflight failed for $1" >&2
  return 1
}
if [[ -z "$resume_green" ]]; then wait_worker "$build_unit" build; fi
wait_worker "$runtime_unit" runtime
wait_heartbeat_after() {
  local minimum=$1 observed
  for attempt in {1..20}; do
    sudo -n systemctl is-active --quiet "$runtime_unit" || break
    observed=$(sql -c "SELECT extract(epoch FROM last_heartbeat_at)
      FROM execution_nodes WHERE id='$node' AND enabled
        AND last_heartbeat_at > to_timestamp($minimum)
        AND observed_cpu_millis >= cpu_millis AND observed_memory_mib >= memory_mib" </dev/null) || return
    if [[ "$observed" =~ ^[0-9]+([.][0-9]+)?$ ]]; then
      echo "$observed"
      return
    fi
    sleep 1
  done
  echo 'Runtime worker did not report a fresh capacity heartbeat' >&2
  return 1
}
first_heartbeat=$(wait_heartbeat_after "$worker_start")
wait_heartbeat_after "$first_heartbeat" >/dev/null
echo 'PASS live runtime node registered capacity and refreshed its heartbeat'
commit=eef2e1277e3ca19467c703e69df8391ec1910b53
repo=preeteshchoudhary/stratos-sample-app
if [[ -z "$resume_green" ]]; then
echo 'Issuing a temporary acceptance API token'
issue_status=0
token=$(operator issue-token stratos-acceptance acceptance editor 2>"$stage/issue.log") || issue_status=$?
token_id=$(awk '$1=="token" && $2=="ID" {print $3}' "$stage/issue.log")
if (( issue_status != 0 )); then
  echo "Operator issue-token failed with exit $issue_status" >&2
  # The operator sends the bearer credential only to stdout.
  cat "$stage/issue.log" >&2
  exit "$issue_status"
fi
if [[ ! "$token_id" =~ ^[a-f0-9-]{36}$ || ! "$token" =~ ^[A-Za-z0-9_-]{43}$ ]]; then
  echo 'Operator returned an unexpected token response' >&2
  exit 1
fi
fi
if [[ -z "$resume_project" ]]; then
echo 'Creating the acceptance project through the API'
project=$(printf '%s\n' "$token" | python3 -c '
import http.client, json, sys
conn = http.client.HTTPConnection("127.0.0.1", int(sys.argv[2]), timeout=10)
body = {"slug": sys.argv[1], "spec": {"replicas": 2, "cpu_millis": 250, "memory_mib": 128}}
conn.request("POST", "/api/v1/projects", json.dumps(body),
             {"Authorization": "Bearer " + sys.stdin.readline().strip(), "Content-Type": "application/json"})
response = conn.getresponse()
if response.status != 201:
    sys.exit(f"Project creation returned HTTP {response.status}")
print(json.load(response)["id"])
' "$slug" "$api_port")
echo "Approving reviewed source for project $project"
operator approve-source stratos-acceptance "$slug" "$repo" "$commit"
else
  project=$resume_project
fi
submit_sample() {
  echo 'Submitting the private sample deployment'
  printf '%s\n' "$token" | as_user stratos-runtime bash -ec '
    read -r STRATOS_API_TOKEN
    export STRATOS_API_TOKEN PYTHONPATH="$HOME/.stratos-api/workers"
    export STRATOS_DOCKER_SOCKET="$1"
    export DOCKER_CONFIG="$HOME/.stratos-registry"
    cd "$HOME"
    shift_args=()
    if [[ "$6" == 1 ]]; then shift_args+=(--rolling); fi
    exec "$HOME/.stratos-venv/bin/python" -u -m stratos_worker.acceptance "$2" "$3" \
      --expect "$4" --api-port "$5" "${shift_args[@]}"
  ' sh "/run/user/$runtime_uid/docker.sock" "$project" "$commit" "$1" "$api_port" "${2:-0}"
}
if [[ "$mode" != routing ]]; then
  submit_sample "$mode"
  if [[ "$mode" == ready ]]; then echo 'PASS private sample deployed through the platform API'; fi
  exit 0
fi

if [[ -n "$resume_green" ]]; then
  host=$runtime_host
elif [[ -n "$resume_project" ]]; then
  host=$(sql -v project="$project" -v blue="$resume_blue" -v node="$node" <<'SQL'
SELECT route.hostname FROM private_project_routes route
JOIN deployment_heads head USING (tenant_id, project_id)
JOIN deployments release ON release.id=head.deployment_id
WHERE route.project_id=:'project'::uuid AND route.node_id=:'node'::uuid
  AND route.active_deployment_id=:'blue'::uuid AND release.id=:'blue'::uuid
  AND release.state='READY';
SQL
)
  if [[ ! "$host" =~ ^[a-z0-9-]+[.]stratos[.]test$ ]]; then
    echo 'Cannot resume: blue release is not the acknowledged READY head on this node' >&2
    exit 1
  fi
else
host="$slug.stratos.test"
sql -v project="$project" -v node="$node" -v host="$host" <<'SQL'
INSERT INTO private_project_routes(tenant_id,project_id,node_id,hostname)
    SELECT tenant_id,id,:'node'::uuid,:'host' FROM projects WHERE id=:'project'::uuid;
SQL
fi
router_unit="stratos-api-router-$$.service"
for attempt in {1..20}; do
  # The snapshot directory is intentionally inaccessible to the VM operator user.
  if sudo -n test -s "$route_dir/snapshots/routes.json"; then break; fi
  sleep 1
done
sudo -n test -s "$route_dir/snapshots/routes.json"
sudo -n systemd-run --quiet --collect --unit="$router_unit" -p User=stratos-router \
  -p SupplementaryGroups=stratos-route-io -p NoNewPrivileges=yes -p ProtectSystem=strict \
  -p ProtectHome=yes -p PrivateDevices=yes -p "ReadWritePaths=$route_dir/ack" \
  -p RuntimeMaxSec=2700 "$router_exec_dir/router" -listen 127.0.0.1:0 \
  -routes "$route_dir/snapshots/routes.json" -ack "$route_dir/ack/routes.json" -liveness-path /health
units+=("$router_unit")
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
url="http://127.0.0.1:$port/version"

wait_for_route() {
  local expected=$1 active
  for attempt in {1..30}; do
    active=$(sql -c "SELECT active_deployment_id FROM private_project_routes WHERE project_id='$project'" </dev/null)
    if [[ "$active" == "$expected" ]]; then break; fi
    sleep 1
  done
  if [[ "$active" != "$expected" ]]; then
    echo "Expected route $expected, last acknowledged deployment was ${active:-none}" >&2
    sudo -n journalctl -u "$router_unit" -o cat --no-pager --lines=12 >&2
    exit 1
  fi
  local ids
  ids=$(as_user stratos-runtime docker --host "unix:///run/user/$runtime_uid/docker.sock" ps \
    --filter "label=stratos.deployment=$expected" --filter 'label=stratos.replica' \
    --format '{{.ID}} {{.Names}}' </dev/null |
    awk '$2 !~ /-ingress$/ {print $1}')
  [[ -n "$ids" ]]
  python3 - "$url" "$host" "$ids" <<'HTTP'
import json
import sys
from urllib.request import Request, urlopen

url, host, instances = sys.argv[1:]
expected = set(instances.split())
if len(expected) != 2:
    raise SystemExit(f"expected two running replica containers, found {len(expected)}")
observed = set()
for _ in range(len(expected) * 3):
    with urlopen(Request(url, headers={"Host": host}), timeout=3) as response:
        observed.add(json.load(response)["instance"])
if observed != expected:
    raise SystemExit(f"route reached unexpected replicas: {observed}, expected {expected}")
HTTP
  echo "PASS live route served both replicas of $expected"
}
if [[ -n "$resume_blue" ]]; then
  blue=$resume_blue
  echo "Resuming with acknowledged blue deployment $blue"
else
  submit_sample ready | tee "$stage/blue.log"
  blue=$(awk '$1=="Deployment" {print $2}' "$stage/blue.log")
  [[ "$blue" =~ ^[a-f0-9-]{36}$ ]]
fi
wait_for_route "$blue"
if (( rolling_api )); then
  capacity=$(sql -F ' ' -c "
    SELECT n.cpu_millis - COALESCE(SUM(r.cpu_millis), 0), d.cpu_millis * d.replicas,
           n.memory_mib - COALESCE(SUM(r.memory_mib), 0), d.memory_mib * d.replicas
    FROM execution_nodes n
    JOIN deployments d ON d.id='$blue'
    LEFT JOIN node_reservations r ON r.node_id=n.id
    WHERE n.id='$node'
    GROUP BY n.id, d.id" </dev/null)
  [[ "$capacity" =~ ^-?[0-9]+\ [0-9]+\ -?[0-9]+\ [0-9]+$ ]]
  read -r free_cpu required_cpu free_memory required_memory <<< "$capacity"
  if (( free_cpu < required_cpu || free_memory < required_memory )); then
    echo "Rolling candidate cannot fit on node $node: CPU ${free_cpu}/${required_cpu} mCPU free/required, memory ${free_memory}/${required_memory} MiB free/required." >&2
    exit 1
  fi
fi
echo 'Starting live traffic sampling before the green deployment'
(
  while true; do
    if ! curl -fsS --max-time 3 -H "Host: $host" "$url" >/dev/null; then
      touch "$stage/traffic-failure"
    fi
    sleep 0.5
  done
) </dev/null &
traffic_pid=$!
if (( rolling_api )); then
  was_enabled=$(sql -c "SELECT rolling_ready FROM execution_nodes WHERE id='$node'" </dev/null)
  [[ "$was_enabled" == f || "$was_enabled" == t ]]
  if [[ "$was_enabled" == f ]]; then
    reset_rolling=1
    sql -c "UPDATE execution_nodes SET rolling_ready=true WHERE id='$node'" </dev/null
  fi
fi
if [[ -n "$resume_green" ]]; then
  green=$resume_green
  echo "Resuming published rolling candidate $green"
  for attempt in {1..240}; do
    state=$(sql -c "SELECT state FROM deployments WHERE id='$green'" </dev/null)
    [[ "$state" == READY ]] && break
    if [[ "$state" == FAILED || "$state" == SUPERSEDED ]] ||
       ! sudo -n systemctl is-active --quiet "$runtime_unit"; then break; fi
    sleep 1
  done
  if [[ "$state" != READY ]]; then
    echo "Rolling candidate $green ended acceptance in state $state" >&2
    exit 1
  fi
else
  submit_sample ready "$rolling_api" | tee "$stage/green.log"
  green=$(awk '$1=="Deployment" {print $2}' "$stage/green.log")
fi
[[ "$green" =~ ^[a-f0-9-]{36}$ && "$green" != "$blue" ]]
wait_for_route "$green"
if (( rolling_api )); then
  [[ "$(sql -c "SELECT state FROM deployments WHERE id='$blue'" </dev/null)" == SUPERSEDED ]]
  if [[ -n "$(as_user stratos-runtime docker --host "unix:///run/user/$runtime_uid/docker.sock" ps -q \
      --filter "label=stratos.deployment=$blue" </dev/null)" ]]; then
    echo 'Rolling base replicas are still running' >&2
    exit 1
  fi
  sudo -n journalctl -u "$runtime_unit" -o cat --no-pager |
    awk -v expected="PASS rolling deployment $green peak replicas=3" '$0 == expected {print; found=1} END {exit !found}'
else
retained=$(sql -c "SELECT previous_deployment_id FROM private_project_routes WHERE project_id='$project'" </dev/null)
[[ "$retained" == "$blue" ]]
echo "Requesting operator rollback from $green to $blue"
if [[ "$(operator rollback-route "$project" "$green")" != "$blue" ]]; then
  echo 'Operator did not select the retained release' >&2
  exit 1
fi
wait_for_route "$blue"
fi
kill "$traffic_pid"
wait "$traffic_pid" || true
traffic_pid=
if [[ -e "$stage/traffic-failure" ]]; then
  echo 'HTTP request failed during cutover or rollback' >&2
  exit 1
fi
if (( rolling_api )); then
  echo 'PASS live API rolling rollout replaced replicas within surge and kept traffic available'
else
  echo 'PASS controller routed live traffic through blue-green cutover and operator rollback'
fi
VM
bash -n "$local_work/acceptance.sh"
{
  echo 'Transferring acceptance files to the VM'
  COPYFILE_DISABLE=1 tar --no-xattrs --no-fflags --exclude='__pycache__' -cf - \
    "${sources[@]}" -C "$local_work" acceptance.sh | guest tar -xf - -C "$stage"
  echo 'Starting VM acceptance runner'
  guest bash "$stage/acceptance.sh" "$checkout" "$stage" "$base" "$mode" "$wait_for_expiry" \
  "$resume_project" "$resume_blue" "$rolling_api" "$resume_green" "$resume_cpu" </dev/null
} 2>&1 | tee "$log"
