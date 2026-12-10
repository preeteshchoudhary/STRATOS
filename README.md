# STRATOS

**A self-healing Git-to-container deployment platform and reliability control plane**

STRATOS turns an approved Git commit into a running, resource-isolated service and manages how traffic moves between releases. It provides a complete control plane, isolated build pipeline, supply-chain verification, health-gated reverse proxy, crash-loop self-healing, progressive canary delivery, reactive and predictive autoscaling, Prometheus/W3C observability, and an embedded dark-theme operator dashboard.

> **Qualification Status:** Verified for **Controlled Development Use** across macOS Docker Desktop and single-node ARM64 Ubuntu Linux (`stratos-node-1`). Multi-worker failover is verified on a single host; multi-VM independent-host HA remains hardware-blocked on 8 GiB hosts and requires external TLS termination before non-loopback deployment.

## Architecture & Workflow

```mermaid
flowchart LR
    Client["Operator / GitHub Webhook"] --> API["Go Control Plane (/api/v1, /metrics, /dashboard)"]
    API -->|stratos_app| DB[("PostgreSQL 16.16 (Migrations 001-021)")]
    DB -->|LISTEN/NOTIFY + Leases| Builder["Isolated Build Worker (Rootless BuildKit)"]
    Builder -->|Trivy + Syft + Cosign| Registry["Private OCI Registry (127.0.0.1:5443)"]
    DB -->|Placement + Leases| Runtime["Rootless Runtime Worker (Docker cgroup v2)"]
    Registry --> Runtime
    Runtime -->|Snapshots + Ack| Router["Health-Gated HTTP Router"]
    Router --> Replicas["Isolated App Replicas"]
```

1. **Approve and submit**: Operators approve exact 40-char Git commits (`approve-source`), and authenticated editors submit deployments with UUID `Idempotency-Key` headers (standard blue-green, rolling with surge/availability budgets, or weighted canary). Signed GitHub webhooks (`POST /api/v1/webhooks/github`) verify `X-Hub-Signature-256` and atomically deduplicate `X-GitHub-Delivery`.
2. **Build and verify**: An isolated `stratos_builder` worker fetches the exact commit without hooks/submodules, enforces a pinned-digest Dockerfile allowlist, builds with rootless BuildKit (`--opt force-network-mode=none`), scans with Trivy (`HIGH,CRITICAL`), generates an SPDX SBOM with Syft, signs with Cosign, persists both `passed` and `rejected` scan findings, and publishes immutable `@sha256:...` digests.
3. **Place, run, and route**: `stratos_executor` workers report live capacity heartbeats, claim workloads via `preferred_execution_node` ranking with bounded 5-second fallback, verify Cosign signatures, inject runtime env vars/secrets cleanly (for both standard and rolling deployments) via ephemeral mode `0600` `--env-file`, launch rootless cgroup-v2 containers behind loopback ingress relays, and publish versioned route snapshots to the Go reverse proxy.
4. **Progressive delivery, autoscaling & self-healing**: Canary rollouts step through `90/10 -> 75/25 -> 50/50 -> 10/90` with router-acknowledged telemetry, pause/resume/promote/rollback operator controls, and automatic error-budget rollback. Active replicas with process exits are reconciled (`reconcile_exits`) up to 3 bounded restarts with exponential backoff (`1s`, `2s`, `4s`), after which crash-loop recovery restores the retained previous `READY` release and opens a deduplicated incident. Reactive and Holt-trend predictive autoscaling manage replica counts within `[min, max]` bounds, cooldowns, and SLO error-budget guards.

## Run the Control Plane

Requires Docker Engine with Compose v2. The default host bind is `127.0.0.1:8080` (`STRATOS_PORT` overrides the port).

```sh
docker compose up -d --build api
docker compose ps
curl -i http://127.0.0.1:8080/readyz
```

Open the operator dashboard at `http://127.0.0.1:8080/dashboard` and issue credentials with:

```sh
TOKEN=$(docker compose run --rm -T --no-deps operator issue-token demo operator editor)
```

Prometheus metrics are exposed at `http://127.0.0.1:8080/metrics`, and optional Prometheus + Grafana + Loki compose definitions live in [infrastructure/observability/compose.yml](infrastructure/observability/compose.yml) (set `GF_SECURITY_ADMIN_PASSWORD` before starting Grafana).

## Verification & Benchmarks

| Command | Coverage |
| --- | --- |
| `make offline` | 61 Python unit tests (deployment graph, sample apps, Git source policy, Dockerfile AST, Trivy/Syft scan policy, rolling policy/env forwarding, crash-loop recovery, reactive/predictive autoscaling) |
| `make test` | Go `vet` and `go test -race -cover` (`internal/api` `97.6%`, `internal/domain` `93.8%`, `internal/routing` `94.6%`; uses local Go or `docker build --target verify ./control-plane`) |
| `STRATOS_VERIFY_WORKER_WAKE=1 make verify` | Full offline tests, all 4 formal state-space models, Compose config, Go race tests, and live PostgreSQL/Docker acceptance (migrations `001`–`021`, `LISTEN`/`NOTIFY` reconnect, canary HTTP, real container crash-loop injection & rollback, node placement & route relocation, autoscale & SLO budget, secret redaction & webhooks, logical & clean-host DB restore, migration drift) |
| `make benchmark-all` | Router microbenchmark (2/20/64 endpoints), reactive vs predictive HTTP autoscaling load test, and control-plane API/DB latency benchmark |
| `bash scripts/verify-in-vm.sh [guest Python path]` | Disposable verification run inside the `stratos-node-1` ARM64 Multipass VM |

## Documentation & Audit Deliverables

- [Architecture](docs/ARCHITECTURE.md) · [API Reference](docs/API.md) · [Security Model](docs/SECURITY_MODEL.md)
- [Installation Guide](docs/INSTALLATION.md) · [Deployment & Operations Guide](docs/DEPLOYMENT_GUIDE.md) · [Troubleshooting Guide](docs/TROUBLESHOOTING.md)
- [Final Status](STRATOS_FINAL_STATUS.md) · [Master Audit Report](STRATOS_FINAL_AUDIT_REPORT.md) · [Audit Tracker](STRATOS_AUDIT_TRACKER.md) · [Verification Matrix](STRATOS_VERIFICATION_MATRIX.md)
- [Security Audit](STRATOS_SECURITY_AUDIT.md) · [Chaos Test Report](STRATOS_CHAOS_TEST_REPORT.md) · [Performance Report](STRATOS_PERFORMANCE_REPORT.md) · [Release Checklist](STRATOS_RELEASE_CHECKLIST.md) · [Handoff](STRATOS_HANDOFF.md)
