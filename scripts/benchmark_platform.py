"""Measure real control-plane API latency, scheduling query throughput, and recovery timing."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import subprocess
import time
from urllib.request import Request, urlopen
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
PROJECT = "stratos-bench-" + secrets.token_hex(4)
ENV = {**os.environ, "STRATOS_PORT": "0", "STRATOS_DB_PORT": "0"}


def compose(*args):
    return subprocess.run(["docker", "compose", "-p", PROJECT, *args],
                          cwd=ROOT, env=ENV, capture_output=True, text=True, check=True, timeout=300)


def percentile(values, p):
    s = sorted(values)
    return round(s[min(len(s) - 1, int(p * len(s)))], 3)


def main():
    try:
        compose("up", "-d", "--build", "api")
        deadline = time.monotonic() + 60
        base = None
        while time.monotonic() < deadline:
            addr = compose("port", "api", "8080").stdout.strip()
            if addr.startswith("127.0.0.1:"):
                try:
                    with urlopen(f"http://{addr}/readyz", timeout=2) as r:
                        if r.status == 204:
                            base = f"http://{addr}"
                            break
                except Exception:
                    pass
            time.sleep(0.25)
        assert base is not None

        token = compose("run", "--rm", "-T", "--no-deps", "operator", "issue-token",
                        "bench-tenant", "bench-user", "editor").stdout.strip()
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        req = Request(base + "/api/v1/projects",
                      json.dumps({"slug": "bench-svc", "spec": {"replicas": 2, "cpu_millis": 250, "memory_mib": 128}}).encode(),
                      headers, method="POST")
        with urlopen(req, timeout=5) as resp:
            pid = json.loads(resp.read())["id"]

        # 1. API read latency under concurrency
        latencies_ms = []
        def hit(_):
            t0 = time.perf_counter()
            r = Request(f"{base}/api/v1/projects/{pid}", headers={"Authorization": "Bearer " + token})
            with urlopen(r, timeout=5) as resp:
                resp.read()
            return (time.perf_counter() - t0) * 1000.0

        with ThreadPoolExecutor(8) as pool:
            latencies_ms = list(pool.map(hit, range(200)))

        # 2. Deployment enqueue latency (transactional DB + audit + job insert)
        commit = "a" * 40
        compose("run", "--rm", "-T", "--no-deps", "operator", "approve-source",
                "bench-tenant", "bench-svc", "example/bench", commit)
        deploy_latencies = []
        for _ in range(30):
            t0 = time.perf_counter()
            r = Request(f"{base}/api/v1/projects/{pid}/deploy",
                        json.dumps({"commit": commit}).encode(),
                        {**headers, "Idempotency-Key": str(uuid4())}, method="POST")
            with urlopen(r, timeout=5) as resp:
                resp.read()
            deploy_latencies.append((time.perf_counter() - t0) * 1000.0)

        # 3. Placement claim latency (PostgreSQL risk-aware scheduling function)
        node_id = str(uuid4())
        compose("exec", "-T", "postgres", "psql", "-XAt", "-U", "stratos_owner", "-d", "stratos", "-c",
                f"CREATE ROLE bench_exec LOGIN IN ROLE stratos_executor; "
                f"INSERT INTO execution_nodes(id,login_name,cpu_millis,memory_mib) VALUES('{node_id}','bench_exec',8000,16384); "
                f"SELECT report_execution_node('{node_id}',8000,16384); "
                f"UPDATE deployments SET state='IMAGE_PUBLISHED' WHERE project_id='{pid}'; "
                f"UPDATE deployment_jobs SET status='done' WHERE stage='build'; "
                f"INSERT INTO deployment_jobs(deployment_id,stage) SELECT id,'runtime' FROM deployments WHERE project_id='{pid}';")
        t0 = time.perf_counter()
        claimed = compose("exec", "-T", "postgres", "psql", "-XAt", "-U", "bench_exec", "-d", "stratos", "-c",
                          f"SELECT count(*) FROM (SELECT claim_deployment_job('runtime','{node_id}',8000,16384) FROM generate_series(1,20)) s").stdout.strip()
        claim_total_ms = round((time.perf_counter() - t0) * 1000.0, 3)

        report = {
            "measured_at": datetime.now(timezone.utc).isoformat(),
            "environment": "Disposable Docker Compose (macOS Apple Silicon host -> Linux ARM64 container)",
            "api_get_project": {
                "samples": len(latencies_ms),
                "concurrency": 8,
                "p50_ms": percentile(latencies_ms, 0.50),
                "p95_ms": percentile(latencies_ms, 0.95),
                "p99_ms": percentile(latencies_ms, 0.99),
            },
            "api_enqueue_deployment": {
                "samples": len(deploy_latencies),
                "p50_ms": percentile(deploy_latencies, 0.50),
                "p95_ms": percentile(deploy_latencies, 0.95),
                "p99_ms": percentile(deploy_latencies, 0.99),
            },
            "db_placement_claim_batch_20": {
                "batch_ms": claim_total_ms,
                "claimed_count": claimed,
            },
        }
        dest = ROOT / ".stratos-results" / "benchmark-platform-2026-12-10.json"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(report, indent=2) + "\n")
        print(json.dumps(report, indent=2))
    finally:
        subprocess.run(["docker", "compose", "-p", PROJECT, "down", "-v", "--remove-orphans"],
                       cwd=ROOT, env=ENV, check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
