# STRATOS Architecture

## Operating Modes

STRATOS separates control-plane state, build isolation, runtime execution, and HTTP routing across distinct privilege boundaries:

1. **Control Plane (`control-plane/cmd/server`)**: Go HTTP API and embedded operator dashboard using the restricted `stratos_app` PostgreSQL login. The operator CLI (`migrate`, `issue-token`, `revoke-token`, `approve-source`, `rollback-route`, `drain-node`, `enable-node`, `relocate-route`) uses the `stratos_owner` connection.
2. **PostgreSQL State & Coordination**: Migrations `001`–`020` store tenants, memberships, revocable tokens, projects, audit logs, deployments, durable build/runtime job leases, transactional notifications (`LISTEN`/`NOTIFY`), private project routes, rolling and canary rollout states, crash-loop exit observations, deduplicated incidents, autoscale policies/decisions, SLO error budgets, environment variables/secrets, scan findings, webhook deliveries, and trace spans.
3. **Isolated Build Worker (`stratos_builder`)**: Claims `build` jobs with expiring durable leases, materializes exact approved Git commits without checkout hooks/submodules (`workers/stratos_worker/source.py`), validates Dockerfile policy (`build.py`), builds with rootless BuildKit (`--opt force-network-mode=none`), scans with Trivy (`HIGH,CRITICAL`, vuln + secret scanners), generates SPDX SBOM via Syft, signs images with Cosign, records findings, and pushes immutable `@sha256:...` digests to the private OCI registry.
4. **Rootless Runtime Worker (`stratos_executor`)**: Reports node capacity heartbeats (`report_execution_node`), claims `runtime` jobs using capacity-aware risk-ranking placement (`preferred_execution_node`) with bounded 5-second fallback, verifies Cosign signatures, pulls by immutable digest, injects runtime env vars/secrets via ephemeral mode `0600` `--env-file`, starts cgroup-v2 resource-limited containers on isolated internal Docker networks fronted by dedicated loopback ingress relays, reconciles active replica crash loops (`reconcile_exits`), and publishes atomic route snapshots.
5. **Health-Gated Router (`control-plane/cmd/router`)**: Consumes immutable route snapshots, probes `/ready` and optional liveness (`/health`), performs weighted traffic splitting for canary rollouts, drains in-flight predecessor requests before writing publication-bound acknowledgements, and exports upstream metrics JSON + Prometheus `/metrics`.

```mermaid
flowchart LR
    Operator["Operator CLI / Dashboard"] -->|Bearer token / Admin| API["Go Control Plane (/api/v1, /metrics)"]
    GitHub["GitHub Webhook"] -->|HMAC-SHA256| API
    API -->|stratos_app| DB[("PostgreSQL 16.16 (Migrations 001-020)")]
    DB -->|LISTEN/NOTIFY + Leases| Builder["Isolated Build Worker (Rootless BuildKit + Trivy + Syft + Cosign)"]
    Builder -->|Immutable Digest| Registry["Private OCI Registry (127.0.0.1:5443)"]
    DB -->|Placement + Leases| Runtime["Rootless Runtime Worker (Docker cgroup v2 + Crash-Loop Reconciler)"]
    Registry --> Runtime
    Runtime -->|Snapshots + Ack| Router["Health-Gated HTTP Router"]
    Router --> Replicas["Isolated App Replicas"]
    Prom["Prometheus / Grafana / Loki"] --> API
    Prom --> Router
```

## Resource Ownership & Consistency

- **Optimistic Concurrency & Audit**: Project spec updates increment `desired_generation` and `resource_version` conditionally (`If-Match`) and append `audit_records` in the same PostgreSQL transaction.
- **Durable Leases & Stale-Worker Fencing**: Workers claim jobs with UUID `lease_id` tokens and 90-second expirations (`lease_until`). Writes require matching `lease_id` and active head ownership (`deployment_heads`).
- **Route & Canary Safety**: Route acknowledgements bind `(version, publication)`. Canary telemetry is accepted only when snapshot version, publication ID, router ack, and fresh sample timestamps match.
- **Crash-Loop Recovery**: Distinct replica exits are deduplicated by `<container_prefix>:<finish_nanos>` in `replica_exit_observations`. Active releases get 3 bounded restarts with exponential backoff (`1s`, `2s`, `4s`); the 4th exit or 3 failed start attempts triggers `apply_crash_loop_terminal`, restoring the retained previous `READY` release (or removing the failing route) and opening a `crash_loop` incident.
- **Multi-Node Placement**: `preferred_execution_node` ranks fresh, enabled, non-draining nodes by lowest dominant post-placement CPU/memory utilization. Fenced node requeue (`requeue_fenced_runtime_job`) and route relocation (`relocate_private_project_route`) require explicit operator node fencing (`enabled=false` or `draining=true`).

## Lab vs Multi-Host Status

- Single-node ARM64 Linux lab (`stratos-node-1`, Ubuntu 24.04.5 LTS) exercises the real Git-to-container BuildKit/Trivy/Syft/Cosign/Rootless Docker/Router pipeline.
- Two-node placement, fencing, and route relocation are verified across two distinct `stratos_executor` worker identities in disposable PostgreSQL; independent two-VM hardware failover remains `BLOCKED` on the 8 GiB Mac host while `stratos-node-1` holds 7.7 GiB RAM.
