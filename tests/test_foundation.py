"""Offline executable checks on the shipped deployment graph and HTTP fixture."""
from contextlib import contextmanager
import importlib.util
import json
from pathlib import Path
import socket
import subprocess
import sys
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "sample-apps/http/app.py"
spec = importlib.util.spec_from_file_location("sample_http", APP)
sample = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sample)
GRAPH = json.loads((ROOT / "control-plane/internal/domain/lifecycle.json").read_text())


class DeploymentGraph(unittest.TestCase):
    def test_all_states_reachable(self):
        reached = set()
        pending = ["RECEIVED"]
        while pending:
            state = pending.pop()
            if state not in reached:
                reached.add(state)
                pending.extend(GRAPH[state])
        self.assertEqual(reached, set(GRAPH))
        self.assertEqual(len(reached), 21)

    def test_promotion_requires_verification(self):
        for state, targets in GRAPH.items():
            if "ACTIVE" in targets:
                self.assertEqual(state, "PROMOTING")
            if "PROMOTING" in targets:
                self.assertIn(state, {"CANARY", "READY"})
            if "READY" in targets:
                self.assertEqual(state, "VERIFYING")
            self.assertNotIn(state, targets)

    def test_terminal_states(self):
        self.assertEqual({k for k, v in GRAPH.items() if not v},
                         {"FAILED", "CANCELLED", "SUPERSEDED", "ROLLED_BACK"})


class SampleApplication(unittest.TestCase):
    def app(self, mode="healthy", chaos=False):
        return sample.Application(mode, "v1", 5, chaos)

    def test_http_wire_response(self):
        app = self.app()
        for path in ("/version", "/work", "/health", "/ready"):
            with self.subTest(path=path), self._sockets() as pair:
                reader, writer = pair
                reader.sendall(f"GET {path} HTTP/1.0\r\nHost: local\r\n\r\n".encode())
                sample.Handler(writer, ("127.0.0.1", 1), SimpleNamespace(application=app))
                packet = reader.recv(8192)
                head, data = packet.split(b"\r\n\r\n", 1)
                self.assertIn(b"200 OK", head)
                self.assertEqual(json.loads(data)["version"], "v1")
                self.assertTrue(json.loads(data)["instance"])

    @staticmethod
    @contextmanager
    def _sockets():
        reader, writer = socket.socketpair()
        with reader, writer:
            yield reader, writer

    def test_slow_start(self):
        now = [100]
        app = sample.Application("slow-start", "v1", 5, False, lambda: now[0])
        self.assertEqual(app.handle("GET", "/health")[0], 200)
        self.assertEqual(app.handle("GET", "/ready")[0], 503)
        now[0] += 5
        self.assertEqual(app.handle("GET", "/ready")[0], 200)

    def test_broken_release(self):
        app = self.app("broken-release")
        for path in ("/ready", "/work"):
            self.assertEqual(app.handle("GET", path)[0], 503)

    def test_chaos_disabled(self):
        for path in ("/dev/crash", "/dev/pressure", "/dev/release"):
            self.assertEqual(self.app().handle("POST", path)[0], 404)

    def test_pressure_is_bounded(self):
        app = self.app(chaos=True)
        for _ in range(2):
            self.assertEqual(app.handle("POST", "/dev/pressure")[1]["held_bytes"], 8 << 20)
        self.assertEqual(app.handle("POST", "/dev/release")[1]["held_bytes"], 0)
        self.assertIsNone(app.pressure)

    def test_opt_in_process_crash(self):
        cmd = "import runpy,sys; app=runpy.run_path(sys.argv[1])['Application']; app('healthy','v1',0,True).handle('POST','/dev/crash')"
        proc = subprocess.run([sys.executable, "-c", cmd, str(APP)], timeout=5)
        self.assertEqual(proc.returncode, 42)


if __name__ == "__main__":
    unittest.main()
