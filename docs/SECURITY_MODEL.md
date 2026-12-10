# STRATOS Security Model & Threat Boundaries

## Trust Boundaries & Implemented Controls

| Actor or Fault | Asset at Risk | Implemented Control | Verification Evidence |
| --- | --- | --- | --- |
| Tenant guessing foreign UUID | Project, deployments, incidents, topology, env | Token authentication before lookup; `tenant_id` predicate in every query; foreign IDs return `404` | `tests/acceptance.py` cross-tenant `404` checks |
| Stolen or revoked bearer token | Tenant API access | 256-bit random tokens, SHA-256 digest storage, membership role check, instant revocation (`revoked_at`) | `api_test.go`, `acceptance.py` |
| Privilege escalation (`viewer` -> write) | Specs, deploys, rollbacks, env, incidents | Endpoint role enforcement (`editor` required for all mutations; `403` for `viewer`) | `api_test.go`, `acceptance.py` |
| Compromised API process | Database DDL, credentials, worker leases | `stratos_app` lacks DDL, `api_tokens` write, `execution_nodes` write, and worker claim privileges | `acceptance.py` privilege assertions |
| Forged or replayed GitHub webhook | Unauthorized build triggers | Constant-time `HMAC-SHA256` verification (`X-Hub-Signature-256`) + `github_webhook_deliveries` replay rejection (`409`) | `api_test.go`, `acceptance.py` |
| Untrusted repository code / Dockerfile | Build host & registry | Exact approved commit (`approve-source`), no checkout hooks/submodules/symlinks, root Dockerfile AST allowlist, pinned base digests, rootless BuildKit `--opt force-network-mode=none` | `test_workers.py`, `stratos-node-1` build acceptance |
| Vulnerable or tampered container image | Production runtime | Trivy `HIGH,CRITICAL` vuln+secret scan gate (exit 42 fail-closed), Syft SPDX SBOM, Cosign offline signing & verification before pull/start | `test_scan.py`, `acceptance.py` wrong-key rejection (`api-deployment.Q5hdm9e7`) |
| Runtime container breakout / lateral net | Host & sibling workloads | Rootless Docker, `--cap-drop ALL`, `--read-only`, `--no-new-privileges`, `--user 65532:65532`, `--pids-limit 64`, `--memory-swap`, internal `--internal` Docker bridge, dedicated ingress relay with `ip_forward=0` | `test_workers.py`, `acceptance.py` (`stratos-node-1`) |
| Secret disclosure in API / logs / `ps` | Project runtime secrets & Git/Cosign keys | Secrets masked as `••••••••` in `GET /env`, injected via ephemeral `0600` `--env-file` deleted immediately after container creation; worker `tool_environment` strips DB/signing secrets | `api_test.go`, `acceptance.py`, `test_workers.py` |
| Stale worker or duplicate request | Release & route integrity | UUID `Idempotency-Key`, optimistic `If-Match` ETag, `lease_id` + `lease_until` worker fencing, publication-bound router acks | `acceptance.py` |
| XSS / Clickjacking on Dashboard | Operator bearer token in memory | Strict CSP (`default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'`), zero `innerHTML` sinks, in-memory token only | `acceptance.py` header checks + browser inspection |

## Operational Boundaries

- Loopback (`127.0.0.1`) is the default bind for API, router, registry, and observability endpoints. Exposing STRATOS on a shared network requires TLS termination, mTLS for internal worker-to-PostgreSQL connections, and reviewed network policy.
- Host operators (`stratos_owner` / root) are trusted in local mode. Keep GitHub App private keys and Cosign signing keys strictly outside build contexts and container images.
