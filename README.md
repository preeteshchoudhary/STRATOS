![STRATOS — Distributed Reliability Control Plane](docs/assets/stratos-banner.svg)

# STRATOS

**Self-healing cloud deployment and distributed reliability control plane.**

STRATOS turns an approved Git commit into a signed container release, routes traffic only to healthy workloads, and automatically recovers from deployment and runtime failures. It explores the reliability and security engineering behind modern developer platforms: isolated build pipelines, lease-fenced orchestration, progressive canary delivery, predictive autoscaling, and real-time operational observability.

**Go · Python · PostgreSQL · Docker · BuildKit · Trivy · Syft · Cosign · Prometheus**

[Latest development release: v1.0.0-beta.2](https://github.com/preeteshchoudhary/STRATOS/releases/tag/v1.0.0-beta.2) · [CI workflow](https://github.com/preeteshchoudhary/STRATOS/actions/workflows/foundation.yml)

[Live Demo Preview](#live-demonstration) · [Architecture](#architecture) · [Dashboard Showcase](docs/SHOWCASE.md) · [Verification](#verified-engineering-results) · [Quick Start](#quick-start) · [Limitations](#known-limitations)

> **Release qualification:** **VERIFIED FOR CONTROLLED DEVELOPMENT USE** across macOS Docker Desktop and a single ARM64 Ubuntu Linux node (`stratos-node-1`). Independent physical-host failover and unrestricted production readiness are not established.

---

## Live Demonstration

Watch real runtime traffic progression, weighted canary routing, automatic HTTP 5xx error-budget rollback, controlled crash-loop recovery (`1s / 2s / 4s` exponential backoff), and predictive autoscaling in the embedded console:

- **Full Demonstration Video (`1920×1080`, `30 FPS`, H.264, `2m 41s`)**: [`docs/assets/demo/stratos-demo.mp4`](docs/assets/demo/stratos-demo.mp4) · [Download from the latest beta release](https://github.com/preeteshchoudhary/STRATOS/releases/download/v1.0.0-beta.2/stratos-demo.mp4)
- **Interactive Screenshot Gallery (12 Views)**: [`docs/SHOWCASE.md`](docs/SHOWCASE.md)

![STRATOS Live Workflow Preview — Deployment to Canary Rollback and Crash-Loop Self-Healing](docs/assets/demo/stratos-preview.gif)

---

## Engineering Highlights

| Capability | Implementation |
| --- | --- |
| **Secure Git-to-Container Delivery** | Exact 40-char commit approval, HMAC-SHA256 webhooks with atomic delivery deduplication, hook/symlink-free checkout, rootless BuildKit (`network=none`), Trivy policy (`HIGH/CRITICAL`), Syft SPDX-2.3 SBOM, Cosign ECDSA signing, and immutable `@sha256` digests |
| **Reliable Control Plane** | Go REST API, tenant-scoped RBAC (`editor`/`viewer`), PostgreSQL role boundaries (`stratos_owner`/`stratos_app`/`stratos_builder`/`stratos_executor`), ETag optimistic concurrency, UUID `Idempotency-Key` admission, durable jobs, expiring leases, and stale-worker fencing |
| **Progressive Delivery** | Standard blue-green, rolling with surge/availability budgets, and weighted canary deployments (`90/10 → 75/25 → 50/50 → 10/90`) with acknowledged Go router snapshots and live pause/resume/promote/rollback controls |
| **Self-Healing & Incident Recovery** | Continuous runtime exit reconciliation with bounded exponential backoff (`1s`, `2s`, `4s`), automatic rollback to a retained healthy release upon retry-budget exhaustion, and deduplicated incident records |
| **Scheduling & Predictive Autoscaling** | Capacity-ranked node placement with heartbeats and drain controls, reactive scaling, Holt linear-trend predictive scaling, cooldown clamping, and SLO error-budget burn protection |
| **Observability & Operations** | Prometheus `/metrics` endpoint, W3C `Traceparent` request spans, structured JSON logs, redacted environment variables/secrets (`••••••••`), and an embedded CSP-enforced eight-view dark operator console |

---

## Architecture

![STRATOS System Architecture Diagram](docs/assets/stratos-architecture.svg)

### Core Deployment Workflow

1. **Approve & Admit**: An operator approves an exact Git commit (CLI or signed GitHub push webhook), and an editor submits a deployment request protected by tenant RBAC and UUID `Idempotency-Key` deduplication.
2. **Build, Scan & Sign**: An isolated `stratos_builder` worker checks out the exact commit without Git hooks or submodules, builds inside rootless BuildKit without network access, enforces Trivy vulnerability thresholds, generates a Syft SPDX-2.3 SBOM, signs with Cosign, persists both `passed` and `rejected` scan findings, and publishes an `@sha256:...` digest to the private OCI registry.
3. **Place & Route**: `stratos_executor` workers report live heartbeats, reserve capacity, inject secrets via ephemeral mode-`0600` env files, launch resource-capped containers behind loopback relays, and publish versioned snapshots acknowledged by the health-gated Go router.
4. **Monitor & Recover**: Weighted canary evaluations, bounded crash-loop restarts, lease fencing, and automatic last-known-good rollback protect active routes without exposing half-initialized or unverified artifacts.

---

## Dashboard Screenshots

Key operational views captured at `1920×1080` from live cluster state (see [the full 12-screenshot walkthrough](docs/SHOWCASE.md) for Nodes & Topology, Env & Secrets, Observability & Traces, Incidents, and Mobile layouts):

| Platform Overview & Cluster Health | Supply-Chain Provenance & SBOM |
| :---: | :---: |
| ![Platform Overview](docs/assets/screenshots/01-platform-overview.png) | ![Supply Chain & SBOM](docs/assets/screenshots/04-supply-chain-security.png) |
| **Progressive Canary Delivery** | **Crash-Loop Self-Healing Recovery** |
| ![Canary Deployment](docs/assets/screenshots/09-canary-deployment.png) | ![Self-Healing Recovery](docs/assets/screenshots/11-self-healing-recovery.png) |

---

## Self-Healing, Supply-Chain & Predictive Autoscaling

- **Bounded Recovery Loops**: Failed container exits trigger deterministic backoff restarts (`1s`, `2s`, `4s`) with duplicate-exit suppression; exceeding the retry budget atomically restores the retained healthy release and opens one deduplicated `crash_loop` incident.
- **Fail-Closed Supply Chain**: Unapproved commits return `403`; mutable Docker base tags are rejected; Trivy scanner failures or policy violations persist `'rejected'` findings and halt promotion before signature or route admission.
- **Predictive Scaling with Error-Budget Guard**: Holt linear-trend estimation anticipates rising RPS trajectories ahead of saturation (`2→5` replicas in controlled testing) while blocking unsafe scale-downs whenever SLO error-budget burn exceeds policy bounds.

---

## Verified Engineering Results

Recorded release qualification on **December 10, 2026** (see [`STRATOS_VERIFICATION_MATRIX.md`](STRATOS_VERIFICATION_MATRIX.md) and [`STRATOS_FINAL_AUDIT_REPORT.md`](STRATOS_FINAL_AUDIT_REPORT.md)):

| Verification Check | Observed Result |
| --- | ---: |
| Python offline unit suite (`make offline`) | **63 / 63 passed** after the beta.2 regression fix |
| PostgreSQL end-to-end acceptance (`tests/acceptance.py`) | **22 / 22 passed** |
| Host verification (`STRATOS_VERIFY_WORKER_WAKE=1 make verify`) | **9 / 9 checks passed** |
| ARM64 Linux VM qualification (`scripts/verify-in-vm.sh`) | **9 / 9 checks passed** |
| Go statement coverage (`-race -cover`) | `api` **97.6%** · `domain` **93.8%** · `routing` **94.6%** |
| Bounded formal models (`verification/*.py`) | **4 models · 727 states · 2,218 transitions** |
| Live Chromium console UI audit (desktop + `390×844` mobile) | **0 console errors · 0 horizontal overflow** |
| Fresh installation & clean-host `pg_restore` drill | **Passed** |

The beta.2 release fixed report-directory creation on fresh CI runners. [Successful foundation workflow](https://github.com/preeteshchoudhary/STRATOS/actions/runs/48552502863) confirms the offline, Go, Compose and acceptance checks.

Note: Go race detection and `go vet` passed cleanly; the opt-in worker `LISTEN`/`NOTIFY` database reconnect check (`STRATOS_VERIFY_WORKER_WAKE=1`) ran and passed on the Mac host (`make verify` inside the default VM script runs non-`WORKER_WAKE` checks).

### Controlled Benchmark Snapshot

| Measurement (`make benchmark-all`) | Recorded Value |
| --- | ---: |
| Control-plane project read (`p50` / `p95`) | `2.690 ms` / `13.236 ms` |
| Deployment admission API (`p50` / `p95`) | `2.342 ms` / `5.421 ms` |
| Weighted router backend selection (2–64 endpoints) | `13.33–92.29 ns/op` · `0 allocs/op` |
| Reactive autoscaling (`p99`, 430 reqs, 0 errors) | `15.13 ms` |
| Predictive autoscaling (`p99`, 430 reqs, 0 errors) | **`7.60 ms`** *(~49.8% lower `p99` in this controlled test)* |

*Benchmarks reflect the tested single-host Docker/PostgreSQL workload (`430` requests per scaling mode) and should not be read as general commercial throughput guarantees.* See [`STRATOS_PERFORMANCE_REPORT.md`](STRATOS_PERFORMANCE_REPORT.md).

---

## Quick Start

Requires Git and Docker Engine with Compose v2. Control-plane listeners bind to loopback `127.0.0.1` by default.

```sh
git clone https://github.com/preeteshchoudhary/STRATOS.git
cd STRATOS
docker compose up -d --build api
docker compose ps
curl -i http://127.0.0.1:8080/readyz
```

Expected readiness response: `HTTP/1.1 204 No Content`.

Issue a short-lived tenant-scoped editor token and open `http://127.0.0.1:8080/dashboard`:

```sh
TOKEN=$(docker compose run --rm -T --no-deps operator issue-token demo operator editor)
```

Keep bearer tokens out of shell logs, screenshots, and source control. See [`docs/INSTALLATION.md`](docs/INSTALLATION.md) and [`docs/DEPLOYMENT_GUIDE.md`](docs/DEPLOYMENT_GUIDE.md) to configure the private registry gateway, enroll workers, authorize source commits, and deploy applications.

### Run Local Verification

```sh
make offline
make test
STRATOS_VERIFY_WORKER_WAKE=1 make verify
make benchmark-all
```

For an existing `stratos-node-1` ARM64 Multipass VM, run `bash scripts/verify-in-vm.sh`.

---

## Repository Structure

| Path | Responsibility |
| --- | --- |
| [`control-plane/`](control-plane/) | Go REST API, weighted HTTP router, migrations `001`–`021`, and embedded dark console |
| [`workers/`](workers/) | Python build, Trivy/Syft/Cosign scan, runtime placement, self-healing, and autoscaling workers |
| [`infrastructure/`](infrastructure/) | Private OCI registry gateway and optional Prometheus/Grafana/Loki observability manifests |
| [`verification/`](verification/) | Formal state-space models for placement, canary, recovery, and autoscaling |
| [`tests/`](tests/) | Unit tests, canary/crash-loop fixtures, and PostgreSQL acceptance suite |
| [`scripts/`](scripts/) | Verification runners, benchmarks, provisioning, and clean-workspace setup helpers |
| [`sample-apps/`](sample-apps/) | Hardened container HTTP test applications (`--enable-dev-chaos` crash fixtures) |
| [`docs/`](docs/) | Architecture, API reference, security model, guides, [showcase gallery](docs/SHOWCASE.md), and demo assets |

## Documentation

| Architecture & Operations | Audit, Security & Verification |
| --- | --- |
| [Architecture Guide](docs/ARCHITECTURE.md) | [Final Completion Status](STRATOS_FINAL_STATUS.md) |
| [API Reference](docs/API.md) | [Master Audit Report](STRATOS_FINAL_AUDIT_REPORT.md) |
| [Security Model](docs/SECURITY_MODEL.md) | [Requirements Traceability Matrix](STRATOS_VERIFICATION_MATRIX.md) |
| [Installation Guide](docs/INSTALLATION.md) | [Security Audit](STRATOS_SECURITY_AUDIT.md) |
| [Deployment & Operations](docs/DEPLOYMENT_GUIDE.md) | [Chaos & Fault-Injection Report](STRATOS_CHAOS_TEST_REPORT.md) |
| [Troubleshooting Guide](docs/TROUBLESHOOTING.md) | [Performance Report](STRATOS_PERFORMANCE_REPORT.md) |
| [Showcase Gallery](docs/SHOWCASE.md) · [Original Scope](docs/PROJECT_OVERVIEW.md) | [Release Checklist](STRATOS_RELEASE_CHECKLIST.md) · [Audit Tracker](STRATOS_AUDIT_TRACKER.md) · [Handoff](STRATOS_HANDOFF.md) |

---

## Known Limitations

- **Single-Host Multi-Worker Scope**: Multi-worker capacity placement, lease fencing, draining, and route relocation passed across multiple worker roles on one host; **independent physical-host failover (`stratos-node-2`) remains `BLOCKED` and unverified** due to `8 GiB` host RAM constraints.
- **Loopback Network & TLS**: Control-plane API, proxy, and registry endpoints bind strictly to loopback (`127.0.0.1`) by default; external TLS termination and ingress hardening are required prior to any non-loopback deployment.
- **Observability Sidecar Stack**: Prometheus `/metrics` and W3C tracing are runtime-verified on the control plane, while the optional external Prometheus/Grafana/Loki Compose stack (`infrastructure/observability/compose.yml`) is configuration-validated (`config --quiet`), not runtime-qualified under load.
- **Qualification Boundary**: Reported test coverage (`93.8%`–`97.6%`) and formal models (`727` states) verify tested invariants and flows; they do not establish unrestricted production readiness.
