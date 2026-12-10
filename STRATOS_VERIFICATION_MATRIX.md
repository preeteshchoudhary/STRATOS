# STRATOS Requirements Traceability & API Verification Matrix

Audit Date: 2026-12-10

---

## 1. Original Roadmap Requirements Matrix (Phases 0–10)

| Req ID | Phase | Requirement Description | Implementation Files | Verification Method | Associated Tests | Actual Result | Runtime Evidence | Remaining Limitation |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| REQ-00 | Phase 0 | Operating modes, trust boundaries, resource model, state graph & ADR | `docs/ARCHITECTURE.md`, `docs/SECURITY_MODEL.md`, `docs/adr/0001-foundation.md`, `internal/domain/lifecycle.json` | Unit graph verification + architectural audit | `test_foundation.py::DeploymentGraph`, `domain_test.go` | **PASS** | `61` offline OK; Go `domain` `93.8%` ok | None |
| REQ-01 | Phase 1 | Control-plane REST API, RBAC, tenant isolation, PostgreSQL migrations `001`–`021`, drift rejection | `cmd/server/main.go`, `internal/api/*`, `internal/store/*`, `migrations/001`–`021` | Unit + live Postgres/API acceptance + fresh install | `api_test.go` (`97.6%`), `tests/acceptance.py` | **PASS** | `.stratos-results/e4c0af50-25e3-4ed3-acf4-f415e89762cc.json` | None |
| REQ-02 | Phase 2 | Authorized Git commit retrieval, rootless BuildKit, Trivy, Syft SPDX SBOM, Cosign signing, private OCI registry | `workers/stratos_worker/{source,git_credential,build,scan,worker}.py`, `infrastructure/registry/*` | Unit tests + VM lab baseline + scan policy audit | `test_workers.py`, `test_scan.py`, `test_private_source.py`, `test_registry.py`, `stratos-node-1` | **PASS** | Live VM Green release `565c0295...`; `test_scan.py` & `test_workers.py` | Non-interactive real GitHub OAuth key run skipped on Mac (key stays on Mac) |
| REQ-03 | Phase 3 | Health-gated reverse proxy, blue-green cutover/rollback, rolling surge/drain & checkpointing | `internal/routing/proxy.go`, `cmd/router/main.go`, `migrations/004`–`007`, `rolling*.py`, `route_publication.py` | Go race tests + microbench + real loopback HTTP acceptance | `proxy_test.go`, `test_workers.py`, `tests/acceptance.py` | **PASS** | `proxy_test.go` (`94.6%` coverage); `acceptance.py` | None |
| REQ-04 | Phase 4 | Distributed placement ranking, node heartbeats, drain/enable/relocate controls, worker fencing | `migrations/008`, `009`, `011`, `018`, `021`, `cmd/server`, `api/operations.go` | Formal placement model + concurrent two-identity DB acceptance | `verification/placement_model.py`, `tests/acceptance.py::exercise_node_placement` | **PARTIAL** | 192 states / 848 transitions; 2-worker DB placement PASS | Independent 2nd Multipass VM **BLOCKED** by 8 GiB Mac RAM |
| REQ-05 | Phase 5 | DB reconnect, crash-loop bounded restarts (`1s/2s/4s`), ingress port refresh, rollback & incident resolution | `migrations/015`–`017`, `workers/stratos_worker/runtime.py`, `store/incidents.go`, `api/dashboard.go` | Formal recovery model + unit + live `POST /dev/crash` Docker injection | `verification/recovery_model.py`, `CrashLoopRecovery`, `exercise_crash_loop` | **PASS** | 114 states / 254 transitions; real container crash rollback PASS | None |
| REQ-06 | Phase 6 | Canary HTTP delivery + pause/resume/promote/rollback APIs, predictive/reactive autoscale & SLO burn guard | `migrations/012`–`014`, `019`, `021`, `autoscale.py`, `store/operations.go` | Formal canary & autoscale models + unit + HTTP traffic + autoscale benchmark | `canary_model.py`, `autoscale_model.py`, `test_autoscale.py`, `exercise_canary_http`, `benchmark_autoscale.py` | **PASS** | 391 canary / 30 autoscale states; HTTP 90/10..10/90 & error-budget rollback PASS | None |
| REQ-07 | Phase 7 | Env/secret redaction & `0600` ephemeral injection, scan findings/provenance API, GitHub HMAC webhooks, `/metrics`, W3C tracing | `migrations/020`, `021`, `api/{operations,observability}.go`, `worker.py`, `infrastructure/observability/*` | Unit + concurrent webhook + DB role privilege + live browser tests | `api_test.go`, `exercise_supply_chain_and_observability`, `observability/compose.yml` config | **PASS** | `459bdd6e...json`; concurrent webhook `[202, 409]`; Compose config exit 0 | Sidecar Grafana/Loki containers not permanently running alongside VM due to RAM |
| REQ-08 | Phase 8 | Commercial dark-theme embedded 8-view console with strict CSP & zero `innerHTML` | `control-plane/internal/api/dashboard/{index.html,style.css,app.js}`, `api/dashboard.go` | API asset/CSP checks + interactive Chromium desktop & `390x844` mobile audit | `tests/acceptance.py`, browser subagent `4afdbff4...` | **PASS** | `0` console errors, `0` HTTP `>=400`, `0` overflow across 8 views | Minor UX lag (~1.5s poll) if switching `#history` before clicking Security tab |
| REQ-09 | Phase 9 | Bounded formal state models & reproducible router, autoscale, and platform benchmarks | `verification/*.py`, `internal/routing/proxy_test.go`, `scripts/benchmark_*.py` | Formal BFS checkers + Go benchmark + HTTP load + API/DB bench | `make benchmark-all`, `scripts/verify.py` | **PASS** | `make benchmark-all` (`task-918`) + 4 formal models exit 0 | Lab scale, not physical multi-host enterprise scale |
| REQ-10 | Phase 10 | Clean-host role/secret/DB/API restore, fresh install, VM qualification & documentation | `tests/acceptance.py::exercise_clean_host_restore`, `scripts/verify-in-vm.sh`, `docs/*`, `README.md` | Fresh temp workspace copy + clean Postgres/API restore + `stratos-node-1` VM qualification | `exercise_clean_host_restore`, fresh-install script, `verify-in-vm.sh` | **PASS** | `vm-verify.XGc1zrrZ` exit 0; fresh install PASS | Physical registry recovery uses documented bootstrap script (`registry/init.py`) rather than live VM takeover |

---

## 2. Control Plane Endpoint Verification Matrix

| Method & Route | Auth | Role | Tenant Check | Validation & Concurrency Tested | Status Codes Verified |
| --- | --- | --- | --- | --- | --- |
| `GET /livez` | Public | None | N/A | HTTP probe | `204` |
| `GET /readyz` | Public | None | N/A | Live DB `EXISTS(SELECT 1 FROM projects)` + failed DB | `204`, `503` (test fixture / readiness probe) |
| `GET /metrics` | Public | None | Aggregate only (no tenant labels) | Prometheus text 0.0.4 format + correlation headers | `200` |
| `GET /dashboard`, `/dashboard/app.js`, `/dashboard/style.css` | Public static | None | Token in memory only | Strict CSP header + live Chromium execution | `200` |
| `POST /api/v1/webhooks/github` | `HMAC-SHA256` (`X-Hub-Signature-256`) | Webhook secret | `approved_sources` repo/commit lookup | Forged sig (`401`), concurrent dedup (`202` vs `409`), body cap (`413`), unconfigured (`503`) | `202`, `401`, `409`, `413` (`503` when secret unset) |
| `GET /api/v1/overview` | Bearer | `viewer`+ | `tenant_id` scoped | Global node count via `list_execution_nodes_summary()` | `200`, `401` |
| `GET /api/v1/nodes` | Bearer | `viewer`+ | Excludes `login_name` | Node health/drain/reservation list | `200`, `401` |
| `GET /api/v1/observability/traces` | Bearer | `viewer`+ | `tenant_id` isolated | Cross-tenant isolation confirmed (`other` sees 0 spans from `alpha`) | `200`, `401` |
| `GET /api/v1/projects` | Bearer | `viewer`+ | `tenant_id` isolated | Cursor `?after=` validation & pagination | `200`, `400`, `401` |
| `POST /api/v1/projects` | Bearer | `editor` | `tenant_id` from token | Unknown fields (`400`), oversized (`413`), invalid spec/slug (`422`), duplicate slug (`409`) | `201`, `400`, `401`, `403`, `409`, `413`, `422` |
| `GET /api/v1/projects/{id}` | Bearer | `viewer`+ | `404` on foreign UUID | Invalid UUID -> `404`; restart persistence | `200`, `401`, `404` |
| `PUT /api/v1/projects/{id}/spec` | Bearer | `editor` | `404` on foreign UUID | `If-Match` required (`428`), malformed (`400`), concurrent race `[200, 412]` | `200`, `400`, `403`, `404`, `412`, `428` |
| `GET /api/v1/projects/{id}/topology` | Bearer | `viewer`+ | `404` on foreign UUID | Node placement, active/retained/head endpoints | `200`, `404` |
| `GET /api/v1/projects/{id}/deployments` | Bearer | `viewer`+ | `404` on foreign UUID | Ordered list + foreign denial | `200`, `404` |
| `POST /api/v1/projects/{id}/deploy` | Bearer | `editor` | `404` on foreign UUID | UUID `Idempotency-Key` (`400`), key mismatch (`409`), unapproved (`403`), quota (`429`), active rolling/canary lock (`409`) | `202`, `400`, `403`, `404`, `409`, `422`, `429` |
| `GET /api/v1/projects/{id}/deployments/{deployment}` | Bearer | `viewer`+ | `404` on foreign UUID | Invalid UUID -> `404` | `200`, `404` |
| `GET /api/v1/projects/{id}/deployments/{deployment}/provenance` | Bearer | `viewer`+ | `404` on foreign UUID | Digest, commit, SPDX packages, `passed` + `rejected` Trivy findings | `200`, `404` |
| `GET /api/v1/projects/{id}/deployments/{deployment}/events` | Bearer | `viewer`+ | `404` on foreign UUID | Negative cursor -> `400`, `after=` replay | `200`, `400`, `404` |
| `GET /api/v1/projects/{id}/deployments/{deployment}/events/stream` | Bearer | `viewer`+ | `404` on foreign UUID | SSE `Last-Event-ID`, 64-stream cap (`429`), 6s short-lived membership recheck | Tested via `acceptance.py` & `deployments.go` |
| `GET /api/v1/projects/{id}/incidents` | Bearer | `viewer`+ | `404` on foreign UUID | Failed / canary rollback / crash-loop incident list | `200`, `404` |
| `POST /api/v1/projects/{id}/incidents/{incident}/resolve` | Bearer | `editor` | `404` on foreign UUID | `viewer` -> `403`, bad UUID -> `404`, idempotent resolve | `200`, `403`, `404` |
| `POST /api/v1/projects/{id}/rollback` | Bearer | `editor` | `404` on foreign UUID | Bad active UUID (`422`), no retained release (`409`), success (`200`) | `200`, `403`, `404`, `409`, `422` |
| `POST /api/v1/projects/{id}/deployments/{deployment}/canary/{pause,resume,promote,rollback}` | Bearer | `editor` | `404` on foreign UUID | `pause` freezes `analyze_canary`, `resume`, `promote`, `rollback` verified end-to-end | `200`, `403`, `404`, `409` |
| `GET /api/v1/projects/{id}/autoscale` | Bearer | `viewer`+ | `404` on foreign UUID | Policy + SLO budget + decision history | `200`, `404` |
| `PUT /api/v1/projects/{id}/autoscale` | Bearer | `editor` | `404` on foreign UUID | Policy bounds validation (`422` on invalid) | `200`, `403`, `404`, `422` |
| `POST /api/v1/projects/{id}/autoscale/evaluate` | Bearer | `editor` | `404` on foreign UUID | Negative/empty `rps_history` -> `422`, SLO burn blocks scale-down | `200`, `403`, `404`, `422` |
| `GET /api/v1/projects/{id}/env` | Bearer | `viewer`+ | `404` on foreign UUID | Secrets always returned masked (`••••••••`) | `200`, `404` |
| `PUT /api/v1/projects/{id}/env` | Bearer | `editor` | `404` on foreign UUID | Regex key check, single-line check rejecting `\n`/`\r`/`\x00` (`422`) | `200`, `403`, `404`, `422` |
| `DELETE /api/v1/projects/{id}/env/{key}` | Bearer | `editor` | `404` on foreign UUID | Missing key -> `404`, deleted -> `204` | `204`, `403`, `404` |
