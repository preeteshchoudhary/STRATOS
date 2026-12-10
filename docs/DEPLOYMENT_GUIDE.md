# STRATOS Deployment & Operations Guide

## 1. Issue Tenant Credentials

```sh
TOKEN=$(docker compose run --rm -T --no-deps operator issue-token demo preetesh editor)
```

Keep the returned bearer token out of logs and version control. Record the token ID printed to stderr for revocation (`operator revoke-token <token-id>`).

## 2. Create a Project and Configure Environment

```sh
curl -sS http://127.0.0.1:8080/api/v1/projects \
  -H "Authorization: Bearer $TOKEN" \
  -H 'Content-Type: application/json' \
  -d '{"slug":"payments-api","spec":{"replicas":2,"cpu_millis":250,"memory_mib":128}}'
```

Set runtime environment variables and secrets (secrets are masked on read and injected via mode `0600` ephemeral `--env-file` at container creation):

```sh
curl -sS -X PUT "http://127.0.0.1:8080/api/v1/projects/$PROJECT_ID/env" \
  -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"key":"API_KEY","value":"redacted-secret","is_secret":true}'
```

## 3. Approve Source Commit & Deploy

Source commits must be approved by the control-plane operator before deployment admission:

```sh
docker compose run --rm -T --no-deps operator approve-source demo payments-api preeteshchoudhary/stratos-sample-app <40-char-sha>
```

### Standard (Blue-Green) Deployment
```sh
curl -sS -X POST "http://127.0.0.1:8080/api/v1/projects/$PROJECT_ID/deploy" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: $(uuidgen | tr A-Z a-z)" \
  -H 'Content-Type: application/json' \
  -d '{"commit":"<40-char-sha>"}'
```

### Rolling Deployment
```sh
curl -sS -X POST "http://127.0.0.1:8080/api/v1/projects/$PROJECT_ID/deploy" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: $(uuidgen | tr A-Z a-z)" \
  -H 'Content-Type: application/json' \
  -d '{"commit":"<40-char-sha>","rolling":{"max_surge":1,"max_unavailable":0,"min_ready_seconds":2,"timeout_seconds":180,"drain_grace_seconds":1}}'
```

### Canary Progressive Deployment
```sh
curl -sS -X POST "http://127.0.0.1:8080/api/v1/projects/$PROJECT_ID/deploy" \
  -H "Authorization: Bearer $TOKEN" \
  -H "Idempotency-Key: $(uuidgen | tr A-Z a-z)" \
  -H 'Content-Type: application/json' \
  -d '{"commit":"<40-char-sha>","canary":{"baseline_weight":90,"candidate_weight":10,"sample_size":20,"max_error_rate":0.05}}'
```

## 4. Operator Controls (Rollback, Drain, Relocation)

- **Blue-green rollback**: `POST /api/v1/projects/{id}/rollback` or `operator rollback-route <project-id> <expected-active-id>`
- **Canary controls**: `POST .../canary/pause`, `.../canary/resume`, `.../canary/promote`, `.../canary/rollback`
- **Drain / disable node**: `operator drain-node <node-id> true`, `operator enable-node <node-id> false`
- **Relocate routed project** (after fencing old node): `operator relocate-route <project-id> <new-node-id>`

## 5. Backup & Clean-Host Restore

```sh
docker compose exec -T postgres pg_dump -U stratos_owner -Fc stratos > stratos-backup.dump
```
On a clean PostgreSQL host, create `stratos_app`, `stratos_builder`, `stratos_executor`, and enrolled worker roles, then restore with:
```sh
pg_restore -U stratos_owner --exit-on-error --single-transaction -d stratos < stratos-backup.dump
```
