# STRATOS Installation Guide

## Prerequisites

### Control Plane (macOS Apple Silicon or Linux)
- Docker Engine with Compose v2 plugin (`docker compose version`)
- Python 3.10+ (tested with Python 3.13)
- Go 1.26.11 (optional on host; `docker build --target verify ./control-plane` runs `go vet` and `go test -race` inside Docker)

### Execution & Build Node (Ubuntu 24.04 LTS ARM64 / Multipass VM)
- Dedicated unprivileged accounts: `stratos-builder`, `stratos-runtime`, `stratos-router`
- Rootless Docker daemon with cgroup v2 (`MemoryLimit`, `CpuCfsQuota`, `PidsLimit`, `SwapLimit`)
- Rootless BuildKit (`buildkitd` + `buildctl`)
- Supply chain tools: `trivy`, `syft`, `cosign` (ARM64 verified digests via `scripts/install-worker-tools.py`)
- Private OCI Distribution registry with TLS CA (`infrastructure/registry/init.py` & `compose.yml`)
- Python virtual environment with `workers/requirements.txt` (`psycopg[binary]`)

## Control Plane Quick Start

```sh
docker compose up -d --build api
curl -i http://127.0.0.1:8080/readyz
```

Compose automatically generates database secrets (`init-secrets`), starts PostgreSQL 16.16 (`postgres`), applies checksum-verified migrations (`migrate`), and launches the restricted-role API (`api`) bound to `127.0.0.1:8080`.

## Worker Node Setup (Co-located Lab / VM)

1. Expose PostgreSQL on loopback for local workers:
   ```sh
   docker compose -f docker-compose.yml -f workers/local-db.yml up -d --build api
   ```
2. Provision private registry & worker trust keys:
   ```sh
   python3 infrastructure/registry/init.py
   docker compose -f infrastructure/registry/compose.yml up -d
   bash scripts/prepare-workers.sh
   bash scripts/prepare-worker-signing.sh
   bash scripts/prepare-rootless-runtime.sh
   ```
3. Enroll worker PostgreSQL credentials:
   ```sh
   mkdir -m 700 -p .stratos-private
   python3 scripts/enroll-worker.py build --credential-file .stratos-private/build.pgpass
   python3 scripts/enroll-worker.py runtime --credential-file .stratos-private/runtime.pgpass \
     --node-id "$NODE_ID" --cpu-millis 3000 --memory-mib 4096
   ```
4. Verify worker preflight and start workers:
   ```sh
   PYTHONPATH=workers python3 -m stratos_worker.worker build --check
   PYTHONPATH=workers python3 -m stratos_worker.worker runtime --check
   ```

## Observability Stack (Optional)

```sh
docker compose -f infrastructure/observability/compose.yml up -d
```
- Prometheus: `http://127.0.0.1:9090`
- Grafana: `http://127.0.0.1:3000`
- Loki: `http://127.0.0.1:3100`
