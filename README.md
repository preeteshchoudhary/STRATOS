# STRATOS

**Self-healing cloud deployment and distributed reliability control plane.**

STRATOS turns an approved Git commit into a signed container release, routes traffic only to healthy workloads, and automatically recovers from deployment and runtime failures. It explores the engineering behind modern developer platforms: secure build pipelines, durable orchestration, progressive delivery and operational visibility.

**Go · Python · PostgreSQL · Docker · BuildKit · Trivy · Syft · Cosign · Prometheus**

[Quick start](#quick-start) · [Architecture](#architecture) · [Engineering highlights](#engineering-highlights) · [Verification](#verification) · [Documentation](#documentation)

> **Release qualification:** Verified for controlled development use on macOS Docker Desktop and a single ARM64 Ubuntu Linux node. Independent-host failover and unrestricted production readiness are not established.

## Engineering highlights

| Capability | Implementation |
| --- | --- |
| Secure Git-to-container delivery | Exact commit approval, signed GitHub webhooks, rootless BuildKit, Trivy vulnerability policy, Syft SPDX SBOM, Cosign signing and immutable image digests |
| Reliable control plane | Go REST API, tenant-scoped RBAC, PostgreSQL transactions, idempotency keys, durable jobs, expiring leases and stale-worker fencing |
| Progressive delivery | Blue-green, rolling and weighted canary deployments with health-gated routing, drain acknowledgements and operator rollback |
| Self-healing | Bounded crash-loop restarts with exponential backoff, automatic rollback to a retained healthy release and deduplicated incidents |
| Scheduling and autoscaling | Capacity-aware placement, node heartbeats, drain controls, reactive and Holt-trend predictive scaling, cooldowns and SLO error-budget guards |
| Observability and operations | Prometheus metrics, W3C trace context, structured logs and an embedded eight-view operator dashboard |

## Architecture

```mermaid
flowchart LR
    Client["Operator / GitHub webhook"] --> API["Go control plane"]
    API --> DB[("PostgreSQL")]
    DB -->|"Durable jobs + leases"| Builder["Rootless build worker"]
    Builder -->|"Scan · SBOM · sign"| Registry["Private OCI registry"]
    DB -->|"Placement + leases"| Runtime["Rootless runtime worker"]
    Registry -->|"Verify + pull by digest"| Runtime
    Runtime -->|"Route snapshots + ack"| Router["Health-gated HTTP router"]
    Router --> Replicas["Isolated application replicas"]
    API --> Dashboard["Operator dashboard"]
```

1. **Approve:** Authorize an exact commit and admit a deployment using a tenant-scoped request and idempotency key.
2. **Build:** Fetch authorized source without hooks or submodules, build with rootless BuildKit and enforce vulnerability policy before signing the artifact.
3. **Deploy:** Verify the image signature and digest, reserve capacity, start resource-limited replicas and publish a versioned routing snapshot.
4. **Recover:** Advance or roll back a release based on health and error budgets; fence obsolete workers and reconcile failed replicas with bounded retries.

See the [architecture guide](docs/ARCHITECTURE.md) and [security model](docs/SECURITY_MODEL.md) for implementation details and trust boundaries.

## Quick start

Requires Git and Docker Engine with Compose v2. The control plane binds to loopback by default.

```sh
git clone https://github.com/preeteshchoudhary/STRATOS.git
cd STRATOS
docker compose up -d --build api
docker compose ps
curl -i http://127.0.0.1:8080/readyz
```

Expected readiness response: HTTP `204`.

Issue a tenant-scoped editor token:

```sh
TOKEN=$(docker compose run --rm -T --no-deps operator issue-token demo operator editor)
```

Open the [local operator dashboard](http://127.0.0.1:8080/dashboard) and enter the token in the authentication form. Keep tokens out of logs, screenshots and version control.

The quick start launches the **control plane**, not the complete build and runtime worker infrastructure. Follow the [installation guide](docs/INSTALLATION.md) and [deployment guide](docs/DEPLOYMENT_GUIDE.md) to configure the private registry, enroll workers, authorize source and deploy an application.

### Operator console

The embedded dashboard provides eight operational views: overview, deployments and logs, nodes and topology, supply chain and SBOM, incidents and recovery, autoscaling and SLO, environment and secrets, and observability and traces.

For a hands-on demonstration, configure the lab workers, deploy an approved sample commit, inspect its artifact provenance, perform a rolling or canary release, and exercise rollback or controlled crash recovery against an isolated test workload. Use the [deployment guide](docs/DEPLOYMENT_GUIDE.md) and [chaos test report](STRATOS_CHAOS_TEST_REPORT.md) for procedures and verification scope.

## Verification

Reported release qualification on December 10, 2026:

| Check | Recorded result |
| --- | ---: |
| Python offline tests | 61 / 61 passed |
| PostgreSQL acceptance cases | 22 / 22 passed |
| Host and ARM64 VM verification | 9 / 9 checks passed on each |
| Go API statement coverage | 97.6% |
| Go domain statement coverage | 93.8% |
| Go routing statement coverage | 94.6% |
| Bounded formal state-space models | 727 reachable states; 2,218 transitions |
| Fresh installation and clean-host database restore | Passed |

Go race detection and vet were also reported clean. The browser audit covered eight dashboard views at desktop and mobile sizes with no reported console errors or horizontal overflow. The opt-in worker database reconnect test passed on the Mac host; it was not enabled during the VM run.

Run the checks locally:

```sh
make offline
make test
STRATOS_VERIFY_WORKER_WAKE=1 make verify
make benchmark-all
```

For an existing configured `stratos-node-1` Multipass VM, run `bash scripts/verify-in-vm.sh`. See the [verification matrix](STRATOS_VERIFICATION_MATRIX.md) for requirement-level results. Historical test and benchmark records are summarized in the linked reports; local raw results are not bundled with this README.

### Performance snapshot

| Controlled benchmark | Recorded measurement |
| --- | ---: |
| Project API read, p50 / p95 | 2.69 / 13.236 ms |
| Deployment admission API, p50 / p95 | 2.342 / 5.421 ms |
| Weighted backend selection (2–64 endpoints) | 13.33–92.29 ns/op; 0 allocations/op |
| Reactive autoscaling, p99 | 15.13 ms |
| Predictive autoscaling, p99 | 7.60 ms |

Predictive scaling reduced p99 latency by **49.8% in the reported controlled workload** (430 requests per mode, zero errors). These results are workload- and hardware-specific, not general production guarantees. See the [performance report](STRATOS_PERFORMANCE_REPORT.md) and reproduce with `make benchmark-all`.

## Repository layout

| Path | Responsibility |
| --- | --- |
| `control-plane/` | Go API, routing, database migrations and embedded dashboard |
| `workers/` | Python build, runtime, recovery and autoscaling workers |
| `infrastructure/` | Private registry and optional observability configuration |
| `verification/` | Bounded models for placement, canary, recovery and autoscaling |
| `tests/` | Offline and integration acceptance tests |
| `scripts/` | Provisioning, benchmarks and qualification |
| `sample-apps/` | Application fixtures |
| `docs/` | Architecture, operations and security documentation |

## Release scope and limitations

- Multi-worker scheduling, lease fencing and route relocation were exercised on a single host. Independent physical-host failover remains unverified.
- API and router endpoints use loopback bindings by default. External TLS termination and additional security qualification are required before non-loopback deployment.
- Prometheus metrics and trace/log APIs are implemented; the optional Prometheus/Grafana/Loki sidecar stack was configuration-validated, not fully runtime-qualified.
- The recorded test coverage and bounded formal models are evidence for specific tested paths, not proof of absence of bugs.

## Documentation

| Design and usage | Verification and operations |
| --- | --- |
| [Architecture](docs/ARCHITECTURE.md) | [Final status](STRATOS_FINAL_STATUS.md) |
| [API reference](docs/API.md) | [Verification matrix](STRATOS_VERIFICATION_MATRIX.md) |
| [Security model](docs/SECURITY_MODEL.md) | [Security audit](STRATOS_SECURITY_AUDIT.md) |
| [Installation](docs/INSTALLATION.md) | [Chaos testing](STRATOS_CHAOS_TEST_REPORT.md) |
| [Deployment and operations](docs/DEPLOYMENT_GUIDE.md) | [Performance report](STRATOS_PERFORMANCE_REPORT.md) |
| [Troubleshooting](docs/TROUBLESHOOTING.md) | [Release checklist](STRATOS_RELEASE_CHECKLIST.md) |
| [Original project scope](docs/PROJECT_OVERVIEW.md) | [Final audit](STRATOS_FINAL_AUDIT_REPORT.md) · [Handoff](STRATOS_HANDOFF.md) |

