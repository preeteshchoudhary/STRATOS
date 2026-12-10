# STRATOS Troubleshooting Guide

## 1. Control Plane Readiness (`/readyz` returns 503)
- **Cause**: PostgreSQL is starting up, or `migrate` has not completed, or `stratos_app` lacks table grants.
- **Check**: `docker compose ps` and `docker compose logs postgres migrate api`.
- **Fix**: Ensure all three volumes (`db`, `app-secret`, `owner-secret`) remain intact together. Never recreate `init-secrets` without resetting `db` or matching passwords.

## 2. Migration Checksum Mismatch
- **Symptom**: `migrate` exits with `migration checksum mismatch: <file>.sql`.
- **Cause**: An already-applied SQL file under `control-plane/migrations/` was modified.
- **Fix**: Revert modifications to existing numbered migrations; always add a new numbered migration file for schema changes.

## 3. Worker Preflight Failures
- **`node Docker daemon must be rootless`**: Verify `STRATOS_DOCKER_SOCKET` points to the unprivileged `stratos-runtime` socket and `docker info` shows `name=rootless` and `CgroupVersion: 2`.
- **`database login lacks the worker role`**: Re-check `PGUSER` / `PGPASSFILE` against `enroll-worker.py` output.
- **`runtime node heartbeat rejected`**: Ensure `observed_cpu_millis >= cpu_millis` and `observed_memory_mib >= memory_mib` in `execution_nodes`.

## 4. Canary or Rolling Admission Returns 409
- **Cause**: Either no active `READY` route baseline exists yet (`ErrRollingUnavailable`), a rolling/canary rollout is already active on the project, or the target node does not have `rolling_ready = true`.
- **Check**: Query `GET /api/v1/projects/{id}/topology` and `GET /api/v1/nodes`.

## 5. GitHub Webhook Returns 401 or 409
- **`401`**: Missing/invalid `X-Hub-Signature-256` HMAC-SHA256 signature, or `STRATOS_GITHUB_WEBHOOK_SECRET` not configured on `api`.
- **`409`**: Duplicate `X-GitHub-Delivery` UUID (replay protection rejected duplicate delivery).

## 6. Crash-Loop Recovery Exhausted
- **Symptom**: Deployment transitions to `FAILED` with incident category `crash_loop`.
- **Behavior**: After 3 distinct replica exits (or 3 failed restart attempts per exit with 1s/2s/4s exponential backoff), STRATOS restores the retained previous `READY` release (if available) or removes the failing route. Inspect `GET /api/v1/projects/{id}/incidents` and resolve once remediated.

## 7. Multipass VM `stratos-node-1` SSH/Network Unreachable
- **Symptom**: `multipass exec stratos-node-1` fails with `No route to host`.
- **Fix**: Ping `192.168.252.2` to refresh `bridge100` ARP entry and verify `multipass list` shows `Running`. Do not allocate a second Multipass VM on an 8 GiB RAM host while `stratos-node-1` holds 7.7 GiB.
