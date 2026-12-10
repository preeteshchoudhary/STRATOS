# STRATOS Control Plane API Reference

All HTTP endpoints are served over IPv4 loopback by default (`127.0.0.1:8080`). Responses include `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, `X-Request-ID`, and W3C `Traceparent` correlation headers.

## Authentication & RBAC

Protected endpoints require `Authorization: Bearer <43-character token>`.
- **viewer**: Read-only access to owned tenant resources (`GET`).
- **editor**: Read and write access to owned tenant resources (`GET`, `POST`, `PUT`, `DELETE`).
- **Tenant Isolation**: Queries filter by the token's `tenant_id`. Foreign UUIDs return `404` for authenticated requests.

## Health & Telemetry

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/livez` | None | Process liveness (`204 No Content`). |
| `GET` | `/readyz` | None | Database readiness check (`204 No Content` or `503`). |
| `GET` | `/metrics` | None | Prometheus text format metrics (`stratos_api_requests_total`, `stratos_api_errors_total`, `stratos_deployments_submitted_total`, `stratos_rollbacks_triggered_total`, `stratos_github_webhooks_total`, `stratos_db_ready`). |
| `GET` | `/api/v1/overview` | Viewer | Tenant summary counts (projects, active/ready/failed deployments, open incidents, healthy/total nodes). |
| `GET` | `/api/v1/observability/traces` | Viewer | Recent correlated trace spans (`observability_traces`) for the tenant. |

## Projects & Specifications

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/api/v1/projects?after=<slug>` | Viewer | Cursor-paginated project list and caller role. |
| `POST` | `/api/v1/projects` | Editor | Create project (`slug`, `spec: {replicas, cpu_millis, memory_mib}`). Returns `201`, `Location`, and `ETag`. |
| `GET` | `/api/v1/projects/{id}` | Viewer | Fetch project details and `ETag`. |
| `PUT` | `/api/v1/projects/{id}/spec` | Editor | Optimistic concurrency update requiring `If-Match: "<version>"`. Returns `412` on version conflict. |
| `GET` | `/api/v1/projects/{id}/topology` | Viewer | Private route hostname, assigned node, active/previous releases, and endpoints. |

## Deployments, Progressive Delivery & Rollback

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/api/v1/projects/{id}/deployments` | Viewer | List recent 50 deployments for the project. |
| `POST` | `/api/v1/projects/{id}/deploy` | Editor | Enqueue approved commit (`commit`, optional `rolling` or `canary` policy). Requires `Idempotency-Key` UUID header. |
| `GET` | `/api/v1/projects/{id}/deployments/{deployment}` | Viewer | Get deployment status, image ref, and strategy policy. |
| `GET` | `/api/v1/projects/{id}/deployments/{deployment}/events?after=<seq>` | Viewer | Cursor-paginated deployment events. |
| `GET` | `/api/v1/projects/{id}/deployments/{deployment}/events/stream` | Viewer | Short-lived SSE stream supporting `Last-Event-ID`. |
| `GET` | `/api/v1/projects/{id}/deployments/{deployment}/provenance` | Viewer | Commit, immutable digest, Dockerfile/context/SBOM SHA-256, and scanner findings. |
| `POST` | `/api/v1/projects/{id}/rollback` | Editor | Blue-green rollback (`expected_active_deployment_id`) restoring retained previous `READY` release. |
| `POST` | `/api/v1/projects/{id}/deployments/{deployment}/canary/pause` | Editor | Pause active canary stage progression. |
| `POST` | `/api/v1/projects/{id}/deployments/{deployment}/canary/resume` | Editor | Resume paused canary stage progression. |
| `POST` | `/api/v1/projects/{id}/deployments/{deployment}/canary/promote` | Editor | Immediately promote `READY` canary candidate to full active traffic. |
| `POST` | `/api/v1/projects/{id}/deployments/{deployment}/canary/rollback` | Editor | Abort canary rollout, mark `FAILED`, restore baseline head, and record `canary_rollback` incident. |

## Incidents, Autoscaling, Environment & Nodes

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `GET` | `/api/v1/projects/{id}/incidents` | Viewer | List deduplicated project incidents (`deployment_failed`, `canary_rollback`, `crash_loop`). |
| `POST` | `/api/v1/projects/{id}/incidents/{incident}/resolve` | Editor | Mark an incident `resolved` with timestamp and resolving user ID. |
| `GET` | `/api/v1/projects/{id}/autoscale` | Viewer | Read autoscaling policy, SLO error budget, and recent scaling decisions. |
| `PUT` | `/api/v1/projects/{id}/autoscale` | Editor | Configure `enabled`, `mode` (`reactive` or `predictive`), `min_replicas`, `max_replicas`, `target_rps`, `target_p95_ms`, `cooldown_seconds`. |
| `POST` | `/api/v1/projects/{id}/autoscale/evaluate` | Editor | Evaluate metrics sample (`rps_history`, `p95_latency_ms`, `requests`, `errors`), update SLO error budget, and apply bounded scaling. |
| `GET` | `/api/v1/projects/{id}/env` | Viewer | List project environment variables (secrets masked as `••••••••`). |
| `PUT` | `/api/v1/projects/{id}/env` | Editor | Upsert environment variable (`key`, `value`, `is_secret`). |
| `DELETE` | `/api/v1/projects/{id}/env/{key}` | Editor | Delete project environment variable. |
| `GET` | `/api/v1/nodes` | Viewer | List enrolled execution nodes with capacity, reserved resources, drain/enabled state, and heartbeat freshness. |

## GitHub Webhooks

| Method | Path | Auth | Description |
| --- | --- | --- | --- |
| `POST` | `/api/v1/webhooks/github` | HMAC-SHA256 | Verifies `X-Hub-Signature-256` against `STRATOS_GITHUB_WEBHOOK_SECRET[_FILE]`, enforces `X-GitHub-Delivery` uniqueness (`409` on replay), and records matching `approved_sources`. |

## Embedded Dashboard

- `GET /dashboard`, `GET /dashboard/app.js`, `GET /dashboard/style.css` — Served with strict CSP (`default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'none'; frame-ancestors 'none'; base-uri 'none'`).
