#!/usr/bin/env bash
# Read durable deployment diagnostics from the verified Multipass checkout.
set -euo pipefail
deployment=${1:?Supply the deployment UUID}
[[ "$deployment" =~ ^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$ ]]
multipass exec stratos-node-1 -- bash -se -- "$deployment" <<'VM'
set -euo pipefail
cd /home/ubuntu/stratos-build.De2WObLF
sudo -n docker compose -f docker-compose.yml -f workers/local-db.yml exec -T postgres \
  psql -X -v ON_ERROR_STOP=1 -v deployment="$1" -U stratos_owner -d stratos <<'SQL'
BEGIN READ ONLY;
SELECT id, state, image_ref IS NOT NULL AS image_recorded
FROM deployments WHERE id = :'deployment'::uuid;
SELECT stage, status, attempts FROM deployment_jobs
WHERE deployment_id = :'deployment'::uuid ORDER BY stage;
SELECT node.id AS node, node.enabled, node.draining, node.rolling_ready,
       node.last_heartbeat_at,
       node.cpu_millis - COALESCE(usage.cpu_millis, 0) AS free_cpu_millis,
       candidate.cpu_millis * candidate.replicas AS required_cpu_millis,
       node.memory_mib - COALESCE(usage.memory_mib, 0) AS free_memory_mib,
       candidate.memory_mib * candidate.replicas AS required_memory_mib,
       route.active_deployment_id, rolling.base_deployment_id,
       base.state AS base_state, base_slot.node_id AS base_reserved_node,
       base_slot.cleanup_token IS NOT NULL AS base_cleanup_pending,
       candidate_slot.node_id AS candidate_reserved_node
FROM deployments candidate
LEFT JOIN private_project_routes route USING (tenant_id, project_id)
LEFT JOIN rolling_release_requests rolling ON rolling.deployment_id = candidate.id
LEFT JOIN execution_nodes node ON node.id = COALESCE(rolling.node_id, route.node_id)
LEFT JOIN LATERAL (
    SELECT SUM(cpu_millis) AS cpu_millis, SUM(memory_mib) AS memory_mib
    FROM node_reservations WHERE node_id = node.id
) usage ON true
LEFT JOIN deployments base ON base.id = rolling.base_deployment_id
LEFT JOIN node_reservations base_slot ON base_slot.deployment_id = base.id
LEFT JOIN node_reservations candidate_slot ON candidate_slot.deployment_id = candidate.id
WHERE candidate.id = :'deployment'::uuid;
SELECT seq, state, reason FROM deployment_events
WHERE deployment_id = :'deployment'::uuid AND state <> 'BUILD_PROGRESS'
ORDER BY seq;
COMMIT;
SQL
VM
