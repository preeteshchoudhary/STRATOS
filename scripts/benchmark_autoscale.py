"""Reproducible burst and sustained-load evaluation comparing reactive vs predictive autoscaling."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "workers"))
from stratos_worker.autoscale import AutoscalePolicy, MetricSample, evaluate_scaling


class ServicePool:
    """Real loopback HTTP servers representing dynamic replica count with finite concurrency."""

    def __init__(self, initial_replicas, per_replica_concurrency=4):
        self.lock = threading.Lock()
        self.replicas = initial_replicas
        self.per_replica_concurrency = per_replica_concurrency
        self.semaphore = threading.Semaphore(initial_replicas * per_replica_concurrency)
        self.inflight = 0
        self.servers = []
        for _ in range(initial_replicas):
            self._start_replica()

    def _start_replica(self):
        pool = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                acquired = pool.semaphore.acquire(timeout=0.5)
                if not acquired:
                    self.send_response(503)
                    self.end_headers()
                    return
                try:
                    with pool.lock:
                        pool.inflight += 1
                        load = pool.inflight
                    # Realistic bounded work delay proportional to queue depth per replica
                    time.sleep(0.004 + 0.003 * max(0, load - pool.replicas))
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")
                finally:
                    with pool.lock:
                        pool.inflight -= 1
                    pool.semaphore.release()

            def log_message(self, *_args):
                pass

        srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.servers.append(srv)

    def scale_to(self, target):
        with self.lock:
            while len(self.servers) < target:
                self._start_replica()
                for _ in range(self.per_replica_concurrency):
                    self.semaphore.release()
            while len(self.servers) > target:
                srv = self.servers.pop()
                srv.shutdown()
                srv.server_close()
                for _ in range(self.per_replica_concurrency):
                    self.semaphore.acquire(blocking=False)
            self.replicas = len(self.servers)

    def url(self, idx):
        port = self.servers[idx % len(self.servers)].server_address[1]
        return f"http://127.0.0.1:{port}/"

    def close(self):
        for srv in self.servers:
            srv.shutdown()
            srv.server_close()
        self.servers.clear()


def run_profile(mode):
    policy = AutoscalePolicy(
        enabled=True,
        mode=mode,
        min_replicas=1,
        max_replicas=8,
        target_rps_per_replica=40.0,
        target_p95_latency_ms=25.0,
        cooldown_seconds=0,
        scale_up_step=3,
        scale_down_step=1,
    )
    # Burst ramp followed by sustained peak and cool-down (requests per 0.5s window)
    phases = [30, 50, 85, 130, 180, 220, 220, 90, 40, 30]
    pool = ServicePool(1)
    samples = []
    history = []
    last_scaled_at = None
    all_latencies = []
    errors = 0
    total_requests = 0
    t0 = time.monotonic()

    try:
        with ThreadPoolExecutor(max_workers=24) as executor:
            for step, target_rps in enumerate(phases):
                step_latencies = []
                step_errors = 0
                window_secs = 0.4
                count = max(12, int(target_rps * window_secs))
                interval = window_secs / count

                def send(i):
                    time.sleep((i % count) * interval * 0.5)
                    start = time.monotonic()
                    try:
                        with urlopen(pool.url(i), timeout=2) as resp:
                            resp.read()
                            return resp.status, (time.monotonic() - start) * 1000.0
                    except Exception:
                        return 503, (time.monotonic() - start) * 1000.0

                window_start = time.monotonic()
                results = list(executor.map(send, range(count)))
                elapsed = max(0.05, time.monotonic() - window_start)
                for code, lat in results:
                    total_requests += 1
                    step_latencies.append(lat)
                    all_latencies.append(lat)
                    if code >= 500:
                        errors += 1
                        step_errors += 1

                step_latencies.sort()
                p95 = step_latencies[min(len(step_latencies) - 1, int(0.95 * len(step_latencies)))]
                observed_rps = count / elapsed
                now = time.monotonic() - t0
                samples.append(MetricSample(now, observed_rps, p95, step_errors / count))
                decision = evaluate_scaling(
                    policy, pool.replicas, samples, last_scaled_at, now,
                    budget_exhausted=(errors / max(1, total_requests)) > 0.05,
                )
                if decision.changed:
                    pool.scale_to(decision.target_replicas)
                    last_scaled_at = now
                history.append({
                    "step": step,
                    "target_load_rps": target_rps,
                    "observed_rps": round(observed_rps, 2),
                    "predicted_rps": round(decision.predicted_rps, 2),
                    "p95_latency_ms": round(p95, 2),
                    "replicas": pool.replicas,
                    "decision": decision.reason,
                })
    finally:
        pool.close()

    all_latencies.sort()
    overall_p95 = all_latencies[min(len(all_latencies) - 1, int(0.95 * len(all_latencies)))]
    overall_p99 = all_latencies[min(len(all_latencies) - 1, int(0.99 * len(all_latencies)))]
    return {
        "mode": mode,
        "total_requests": total_requests,
        "errors": errors,
        "overall_p95_ms": round(overall_p95, 2),
        "overall_p99_ms": round(overall_p99, 2),
        "peak_replicas": max(item["replicas"] for item in history),
        "steps": history,
    }


def main():
    reactive = run_profile("reactive")
    predictive = run_profile("predictive")
    report = {
        "measured_at": datetime.now(timezone.utc).isoformat(),
        "workload": "10-step burst ramp (30->220 RPS) + sustained peak + cooldown on loopback HTTP replicas",
        "reactive": reactive,
        "predictive": predictive,
    }
    dest = ROOT / ".stratos-results" / "benchmark-autoscale-2026-12-10.json"
    dest.parent.mkdir(exist_ok=True)
    dest.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"reactive_p95_ms": reactive["overall_p95_ms"],
                      "predictive_p95_ms": predictive["overall_p95_ms"],
                      "reactive_errors": reactive["errors"],
                      "predictive_errors": predictive["errors"],
                      "report": str(dest.relative_to(ROOT))}, indent=2))


if __name__ == "__main__":
    main()
