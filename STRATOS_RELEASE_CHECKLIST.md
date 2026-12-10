# STRATOS Release Quality Checklist

Evaluated: 2026-12-10

| Gate | Requirement | Status | Evidence / Blocker |
| --- | --- | --- | --- |
| **1. Core Requirements** | Phases 0–3, 5–10 implemented & verified; Phase 4 single-host multi-worker verified | **PASS / PARTIAL (Phase 4)** | `STRATOS_VERIFICATION_MATRIX.md`; 2nd physical VM (`stratos-node-2`) **BLOCKED** on 8 GiB Mac host RAM |
| **2. Acceptance & Regression Suites** | `make offline`, `make test`, `STRATOS_VERIFY_WORKER_WAKE=1 make verify`, `scripts/verify-in-vm.sh` exit `0` | **PASS** | `e4c0af50-25e3-4ed3-acf4-f415e89762cc.json`, `vm-verify.XGc1zrrZ`, `61` offline tests, Go `-race` tests (`97.6%` API, `93.8%` domain, `94.6%` routing) |
| **3. Critical / High Security Findings** | Zero unresolved `CRITICAL` or `HIGH` security defects | **PASS** | All `HIGH` findings (`SEC-01`, `SEC-02`) and `MEDIUM`/`LOW` findings resolved & regression-tested (`STRATOS_SECURITY_AUDIT.md`) |
| **4. Tenant Isolation & RBAC** | Cross-tenant `404` & `viewer` `403` verified across all protected endpoints | **PASS** | Verified in `api_test.go` and `acceptance.py` (including `/env`, `/provenance`, `/autoscale`, `/canary/*`, `/traces`, `/incidents`) |
| **5. Database Integrity** | Migrations `001`–`021` replay, drift rejection, `stratos_app` privilege boundaries & clean `pg_restore` | **PASS** | `acceptance.py::exercise_backup_restore`, `exercise_clean_host_restore`, drift rejection |
| **6. Supply Chain Enforcement** | Approved commit, BuildKit isolation, Trivy policy + persisted `'rejected'` findings, Syft SBOM, Cosign verification | **PASS** | `test_workers.py`, `test_scan.py`, `acceptance.py`, live VM Green release `565c0295...` |
| **7. Worker Fencing & Self-Healing** | Lease fencing, owner-disable requeue, DB reconnect, crash-loop restarts (`1s/2s/4s`) + auto-rollback | **PASS** | `STRATOS_CHAOS_TEST_REPORT.md` & `4` formal models (`727` states) |
| **8. Frontend Verification** | Embedded dark-theme console verified live in Chromium across desktop & `390x844` mobile | **PASS** | `0` console errors, `0` HTTP >=400, `0` mobile horizontal overflow (`4afdbff4...`) |
| **9. Fresh Installation** | Clean temporary copy reproduces setup, migrations, `/readyz`, `/stratos probe`, token, deploy, `/metrics` | **PASS** | Isolated fresh-install run (`task-895`, exit `0`) |
| **10. Documentation Accuracy** | Accurate architecture, security model, troubleshooting, API docs, honest single-host vs HA classification | **PASS** | All 9 required deliverables + `docs/*` aligned with observed code & outputs |
| **11. Production / HA Multi-Host Gate** | Independent multi-VM failover on separate hosts | **BLOCKED** | Requires >8 GiB host RAM or external second Linux host -> Classified **B. VERIFIED FOR CONTROLLED DEVELOPMENT USE** |
