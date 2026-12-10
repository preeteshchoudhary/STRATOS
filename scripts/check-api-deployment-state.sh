#!/usr/bin/env bash
# Inventory the verified checkout and live services before updating persistent workers.
set -euo pipefail
cd "$(dirname "$0")/.."
checkout=/home/ubuntu/stratos-build.De2WObLF
mkdir -p .stratos-results
log=$(mktemp "$PWD/.stratos-results/api-state.XXXXXXXX")
echo "Mac evidence: $log"
{
  echo 'Comparing worker and migration files with the VM checkout'
  python3 - <<'PY' | multipass exec stratos-node-1 -- python3 -c '
import hashlib, json, sys
from pathlib import Path
root = Path(sys.argv[1])
if not root.is_dir():
    sys.exit("Verified checkout unavailable")
expected = json.load(sys.stdin)
guest = {str(p.relative_to(root)) for pattern in ("workers/**/*.py", "infrastructure/postgres/**/*.sql", "control-plane/**/*.sql") for p in root.glob(pattern)}
for name in sorted(set(expected) | guest):
    if name not in expected:
        print("VM only", name)
    elif name not in guest:
        print("Mac only", name)
    elif hashlib.sha256((root/name).read_bytes()).hexdigest() != expected[name]:
        print("Different", name)
print("Compared", len(set(expected) | guest), "source files")
' "$checkout"
import hashlib, json
from pathlib import Path
print(json.dumps({str(p): hashlib.sha256(p.read_bytes()).hexdigest()
                  for pattern in ("workers/**/*.py", "infrastructure/postgres/**/*.sql", "control-plane/**/*.sql")
                  for p in Path(".").glob(pattern)}))
PY
  multipass exec stratos-node-1 -- bash -se -- "$checkout" <<'VM'
set -euo pipefail
cd "$1"
compose=(sudo -n docker compose -f docker-compose.yml -f workers/local-db.yml)
"${compose[@]}" ps --format '{{.Service}} {{.State}}'
"${compose[@]}" port api 8080
"${compose[@]}" exec -T postgres psql -X -v ON_ERROR_STOP=1 -U stratos_owner -d stratos <<'SQL'
BEGIN READ ONLY;
SELECT count(*) AS enrolled_runtime_nodes FROM execution_nodes;
SELECT count(*) AS worker_logins FROM pg_roles WHERE left(rolname,10)='stratos_w_';
SELECT state, count(*) FROM deployments GROUP BY state ORDER BY state;
COMMIT;
SQL
for account in stratos-builder stratos-runtime; do
  echo "$account worker processes"
  ps -eo uid=,args= | awk -v uid="$(id -u "$account")" '$1 == uid && /[p]ython[^ ]* -m stratos_worker\.worker (build|runtime)( |$)/ {n++} END {print n+0}'
done
echo 'PASS API deployment inventory collected'
VM
} 2>&1 | tee "$log"
