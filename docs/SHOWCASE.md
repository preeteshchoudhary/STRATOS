# STRATOS Platform Showcase & Walkthrough

![STRATOS Banner](assets/stratos-banner.svg)

This gallery documents live screenshots and real-time recordings captured from the running STRATOS control plane, embedded operator console, container build/scan workflow, health-gated reverse proxy, and self-healing recovery loop.

> **Qualification scope:** Verified for controlled development use on macOS Docker Desktop and a single ARM64 Ubuntu Linux node (`stratos-node-1`). Independent physical-host failover remains unverified and blocked on 8 GiB hosts.

---

## Live Demonstration Recordings

- **Full Platform Demonstration Video (`1920×1080`, `30 FPS`, H.264, `2m 41s`)**: [stratos-demo.mp4](assets/demo/stratos-demo.mp4) *(also attached to GitHub Release `v1.0.0-beta.1`)*
- **Animated Workflow Preview (`Deployment → Canary → Rollback → Crash-Loop Recovery`)**:

![STRATOS Live Workflow Preview](assets/demo/stratos-preview.gif)

---

## Dashboard Walkthrough

### 1. Platform Overview
Tenant-scoped overview showing live API readiness (`HTTP 204`), project counts, ready/failed releases, open incidents, healthy execution nodes (`2/2`), optimistic ETag spec controls, and continuous `1.5s` polling.

![Platform Overview](assets/screenshots/01-platform-overview.png)

### 2. Deployments & Live Event Logs
Submitting an approved 40-character commit launches the build-to-runtime state machine (`QUEUED → BUILDING → READY`), publishes an immutable `@sha256:...` digest, and streams deployment events chronologically.

![Deployments and Logs](assets/screenshots/02-deployments-and-logs.png)

### 3. Execution Nodes & Route Topology
Private project hostname routing (`orders.stratos.test`), assigned execution node UUID, active deployment tracking, loopback endpoints (`127.0.0.1:18081`), and live multi-worker CPU/RAM reservations.

![Nodes and Topology](assets/screenshots/03-nodes-and-topology.png)

### 4. Software Supply-Chain Provenance & SBOM
Every release records deterministic source context, Dockerfile, and SPDX-2.3 SBOM hashes alongside policy-enforced Trivy, Syft, and Cosign verification findings.

![Supply Chain Security](assets/screenshots/04-supply-chain-security.png)

### 5. Progressive Canary Deployment
Canary rollouts route weighted traffic behind the Go reverse proxy (`90/10 → 75/25 → 50/50 → 10/90`) with acknowledged telemetry and live operator controls (`Pause`, `Resume`, `Promote`, `Rollback`).

![Canary Deployment](assets/screenshots/09-canary-deployment.png)

### 6. Automatic Canary Rollback
When candidate HTTP 5xx errors exceed `max_error_rate`, STRATOS automatically terminates the rollout (`FAILED`), preserves the retained healthy baseline release, and opens an incident record.

![Automatic Rollback](assets/screenshots/10-automatic-rollback.png)

### 7. Crash-Loop Detection & Self-Healing Recovery
Controlled container crash injection (`POST /dev/crash` ×4) demonstrates bounded exponential-backoff restarts (`1s`, `2s`, `4s`) up to the retry budget, followed by automatic restoration of the retained `blue-stable` release.

![Self-Healing Recovery](assets/screenshots/11-self-healing-recovery.png)

### 8. Incident Lifecycle & Recovery Audit
Deduplicated `crash_loop` and `canary_rollback` incidents surface automatically in the operator console with role-restricted resolution controls (`editor` only).

![Incidents and Recovery](assets/screenshots/05-incidents-and-recovery.png)

### 9. Predictive Autoscaling & SLO Error-Budget Guard
Holt linear-trend predictive scaling ramps replica targets proactively ahead of rising RPS trajectories, while SLO error-budget burn blocks unsafe scale-down operations.

![Predictive Autoscaling](assets/screenshots/06-predictive-autoscaling.png)

### 10. Runtime Environment Variables & Secret Redaction
Non-secret runtime keys display cleanly while secrets remain masked as `••••••••` across API and UI views and are materialized only inside ephemeral mode-`0600` worker env files.

![Environment and Secrets](assets/screenshots/07-environment-and-secrets.png)

### 11. Prometheus Metrics & Distributed W3C Tracing
Control-plane `/metrics` counters (`stratos_api_requests_total`, error classes, submitted deployments, operator rollbacks, DB readiness) alongside tenant-isolated `Traceparent` request spans.

![Observability and Traces](assets/screenshots/08-observability-and-traces.png)

### 12. Responsive Mobile Operator Console (`390×844`)
Responsive CSS layout validated at `390×844` with zero horizontal overflow and accessible navigation controls.

![Mobile Dashboard](assets/screenshots/12-mobile-dashboard.png)

---

## Architecture Diagram

![STRATOS Architecture](assets/stratos-architecture.svg)
