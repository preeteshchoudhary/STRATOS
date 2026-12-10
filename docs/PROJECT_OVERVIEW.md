# STRATOS

**A Git-to-container deployment platform and reliability control plane**

STRATOS turns an approved Git commit into a running service and manages how
traffic moves between releases. It is a portfolio project that explores the
systems work behind a deployment platform, including durable job execution,
artifact verification, health-gated routing, and recovery when a worker stops
mid-rollout. The deployment workflows below have been exercised on a private,
single-node ARM64 Linux lab. The release scope describes the full platform
design and its remaining acceptance gates.

## What happens when you deploy

1. **Approve and submit.** An operator approves an exact commit. An authenticated
   editor requests a deployment with an idempotency key. The Go API records the
   intent and build job in PostgreSQL so retries can replay the original request.
2. **Build and verify.** An isolated worker fetches the approved source with a
   short-lived read-only credential. Rootless BuildKit builds the image, Trivy
   applies the scan policy, Syft generates a software bill of materials (SBOM),
   and Cosign signs the image published to a private OCI registry.
3. **Run and route.** The runtime verifies the signature, pulls by immutable
   digest, and starts resource-limited containers with rootless Docker. A
   private HTTP router uses readiness and liveness probes to decide which
   replicas can receive requests.
4. **Cut over or roll back.** Blue-green deployment moves traffic to a ready
   release and can switch back to the retained release. Rolling deployment
   replaces replicas incrementally within the requested surge and availability
   limits. The worker waits for the router to acknowledge a drained route
   before stopping the corresponding old replica.

```mermaid
flowchart LR
    Client["Deployment request"] --> API["Go control plane"]
    API --> DB[("PostgreSQL jobs and state")]
    DB --> Builder["Isolated build worker"]
    Builder --> Registry["Private OCI registry"]
    DB --> Runtime["Rootless execution worker"]
    Registry --> Runtime
    Runtime --> Router["Health-gated HTTP router"]
    Router --> Replicas["Application replicas"]
```

## Engineering decisions

| Concern | Implementation |
| --- | --- |
| Duplicate requests and restarted workers | PostgreSQL-backed jobs, idempotency keys, expiring leases, and lease tokens that reject writes from a stale worker |
| Safe traffic changes | Versioned route snapshots, health checks, and drain acknowledgements bound to the exact publication |
| Artifact trust | Exact commit approval, image scanning, an SBOM, signature verification, and deployment by digest |
| Tenant and host isolation | Tenant-scoped APIs, distinct database and worker identities, and rootless containers with per-replica resource limits |

**Stack** · Go, Python, PostgreSQL, Docker Compose, rootless Docker, BuildKit,
OCI Distribution, Trivy, Syft, and Cosign.

## Verified in the lab

- **Signed deployment:** The API took an approved private commit to two ready
  replicas. The runtime rejected a signature checked with the wrong key, and
  the builder rejected an expired source credential.
- **Blue-green cutover and rollback:** Live HTTP requests reached both candidate
  replicas after cutover and both previous replicas after operator rollback.
- **Rolling deployment:** The live API-to-worker rollout replaced a
  two-replica release with a peak of three replicas. The acceptance sampler
  reported no HTTP failures during that run.
- **Controller restart:** A separate rolling test interrupted the controller
  after route acknowledgement. It resumed from the saved checkpoint and the
  independent HTTP sampler reported no failures across the restart.
- **Control-plane correctness:** Database acceptance covered tenant scoping,
  migration replay and drift rejection, policy admission, idempotent request
  replay, stale-worker fencing, and atomic route activation.

## Full release scope

| Area | Target behavior | Release evidence |
| --- | --- | --- |
| Multi-node scheduling | Enroll workers, track heartbeats, and reserve capacity before placing replicas. Drain a node and reschedule its workloads onto eligible nodes. | Exercise concurrent placement, capacity exhaustion, worker draining, and loss of a node in a multi-node setup. |
| Recovery and reconciliation | Compare desired state with observed state, detect crash loops, and apply bounded recovery policies. Record incidents and fence obsolete actions. | Inject worker crashes, node loss, and stale operations. Verify recovery, audit history, and the resulting traffic behavior. |
| Progressive delivery | Advance a canary through weighted traffic stages using service-level objectives and error budgets. Support operator pause, promotion, and rollback. | Demonstrate promotion of a healthy candidate and rollback of a failing candidate under measured traffic. |
| Autoscaling | Scale replicas using load and resource signals, with bounds and stabilization. Evaluate predictive scaling against a reactive baseline. | Reproduce burst and sustained-load tests and report latency, capacity, and scaling behavior. |
| Security and observability | Extend signed-image and tenant controls with secret lifecycle management, quotas, replayable logs, metrics, distributed traces, and dashboards. | Exercise access isolation and secret handling. Trace a deployment and recovery through correlated events, metrics, and logs. |
| Operator dashboard | Show projects, live deployment events, topology, replica health, release history, incidents, and authorized release controls. | Demonstrate end-to-end backend integration, role enforcement, and live status changes. |
| Correctness and benchmarks | Model critical state transitions. Test concurrency and failure paths, then benchmark routing, scheduling, deployments, recovery, and scaling. | Publish the workload, environment, and reproducible measurements alongside the results and limitations. |
| Release qualification | Provide reproducible setup, migration and rollback procedures, backup and restore drills, a security review, and a documented readiness assessment. | Deploy a clean environment and restore it from backup. Review the complete evidence and record known limitations. |

In the target workflow, an operator reviews a commit and requests a rollout.
STRATOS builds and verifies the artifact, places replicas on eligible nodes,
and sends candidate traffic only after health checks pass. If the candidate
breaches its rollout thresholds, the controller selects the recovery policy,
restores eligible traffic, and records the incident so an operator can
investigate it.

## Project status

The project is under active development. The verified work covers the
single-node Git-to-container and release-routing workflows above. Multi-node
failure recovery, automated canary analysis and autoscaling, the operator
dashboard, and release qualification are remaining milestones.
