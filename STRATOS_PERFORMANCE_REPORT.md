# STRATOS Performance Report

Measured After All Audit Repairs: 2026-12-10  
Command Executed: `make benchmark-all` (`task-918`, exit code `0`)

---

## 1. Environment & Methodology

- **Host Hardware**: Apple Silicon MacBook Pro, `8 GiB` host RAM (`hw.memsize=8589934592`), macOS running Docker Desktop Linux ARM64 VM alongside Multipass `stratos-node-1`.
- **Target Scope**:
  1. Isolated Go router selection microbenchmark (`BenchmarkWeightedBackendSelection` inside `linux/arm64` `--network none` container).
  2. Real HTTP loopback load benchmark comparing reactive vs Holt double-exponential predictive autoscaling (`scripts/benchmark_autoscale.py`).
  3. End-to-end disposable Compose control-plane HTTP & PostgreSQL scheduling throughput benchmark (`scripts/benchmark_platform.py`).
- **Disclaimers**: Measurements reflect single-host lab hardware (`Mac + Docker Compose`), not physical multi-datacenter enterprise scale.

---

## 2. Go Weighted Router Microbenchmark (`make benchmark`)

- **Command**: `docker run --rm --network none <build-image> go test -mod=readonly -run '^$' -bench '^BenchmarkWeightedBackendSelection$' -count 3 ./internal/routing`
- **Architecture**: `linux/arm64` (`pkg: stratos.local/control-plane/internal/routing`)

| Backend Count | Run 1 (`ns/op`) | Run 2 (`ns/op`) | Run 3 (`ns/op`) | Allocations (`B/op`, `allocs/op`) |
| --- | --- | --- | --- | --- |
| **2 endpoints** | `13.95` | `13.46` | `13.33` | `0 B/op`, `0 allocs/op` |
| **20 endpoints** | `31.44` | `31.24` | `31.24` | `0 B/op`, `0 allocs/op` |
| **64 endpoints** | `89.83` | `92.29` | `91.22` | `0 B/op`, `0 allocs/op` |

---

## 3. Control-Plane API & PostgreSQL Placement Latency (`scripts/benchmark_platform.py`)

Source: [`.stratos-results/benchmark-platform-2026-12-10.json`](file:///Users/preeteshchoudharygmail.com/Desktop/STRATOS/.stratos-results/benchmark-platform-2026-12-10.json)

| Workload | Sample Size / Concurrency | p50 (`ms`) | p95 (`ms`) | p99 (`ms`) | Total / Notes |
| --- | --- | --- | --- | --- | --- |
| `GET /api/v1/projects/{id}` | 200 requests, concurrency 8 | `2.690` | `13.236` | `21.881` | Full auth + tenant DB lookup |
| `POST /api/v1/projects/{id}/deploy` | 30 requests (sequential) | `2.342` | `5.421` | `15.680` | Transactional queue + head + job + event |
| `claim_deployment_job('runtime', ...)` | 20 sequential SQL placement claims | — | — | — | `95.162 ms` batch total (`20` claimed) |

---

## 4. Predictive vs Reactive Autoscaling Load Benchmark (`scripts/benchmark_autoscale.py`)

Source: [`.stratos-results/benchmark-autoscale-2026-12-10.json`](file:///Users/preeteshchoudharygmail.com/Desktop/STRATOS/.stratos-results/benchmark-autoscale-2026-12-10.json)  
Workload: 10-step burst ramp (`30 -> 220 -> 30 RPS`) across `430` real HTTP requests per mode against bounded-concurrency loopback HTTP replicas (`target_rps_per_replica=40`, `target_p95_latency_ms=25`).

| Mode | Total Requests | Errors | Overall p95 (`ms`) | Overall p99 (`ms`) | Peak Replicas | Step-0 Burst p95 (`ms`) | Step-1 Forecast Behavior |
| --- | --- | --- | --- | --- | --- | --- | --- |
| **Reactive** | `430` | `0` | `7.29` | `15.13` | `5` | `30.23` (2 replicas) | Scaled to `3` on observed `97.96` RPS (`step 7` p95 `15.13ms`) |
| **Predictive (Holt Trend)** | `430` | `0` | `7.04` | `7.60` | `7` | `7.75` (2 replicas) | Forecasted `180.04` RPS at step 1 -> scaled early to `5` replicas (`p95 6.98ms`) |

**Key Observation**: Reactive autoscaling lagged the ramp spike (hitting `30.23 ms` p95 at step 0 and `15.13 ms` at step 7), whereas Holt trend predictive scaling anticipated the surge by step 1, cutting overall tail `p99` latency by ~50% (`7.60 ms` vs `15.13 ms`).

---

## 5. Bottleneck & Optimization Observations

- **API Poll Cadence (`app.js`)**: Embedded dashboard polls 10 endpoints via `Promise.all` every `1.5s`. On single-operator local use this executes in `<5 ms`; at high concurrent operator counts, combining overview/project/nodes into a summary endpoint or increasing idle poll interval to `3–5s` would cut DB read queries proportionally.
- **Database Pool & `statement_timeout`**: `config.go` pins `MaxConns = 12` and `statement_timeout = 8000ms` cleanly preventing runaway queries.
