"""Stateless HTTP fixture for readiness, process exits and bounded pressure."""
import argparse
import hashlib
import json
import os
import socket
import time
from http.server import BaseHTTPRequestHandler, HTTPServer


class Application:
    def __init__(self, mode, version, delay, chaos, clock=time.monotonic):
        if mode not in {"healthy", "slow-start", "broken-release"}:
            raise ValueError("unknown sample mode")
        if not 0 <= delay <= 60:
            raise ValueError("startup delay must be between 0 and 60 seconds")
        self.mode = mode
        self.version = version
        self.instance = socket.gethostname()
        self.ready_at = clock() + (delay if mode == "slow-start" else 0)
        self.clock = clock
        self.chaos = chaos
        self.pressure = None

    def handle(self, method, path):
        status = 200
        body = {"version": self.version, "instance": self.instance}
        if method == "GET" and path in {"/health", "/version"}:
            return status, body
        if method == "GET" and path == "/ready":
            ready = self.mode != "broken-release" and self.clock() >= self.ready_at
            return (200 if ready else 503), {**body, "ready": ready}
        if method == "GET" and path == "/work":
            body["checksum"] = hashlib.sha256(self.version.encode()).hexdigest()
            return (503 if self.mode == "broken-release" else 200), body
        if method == "POST" and self.chaos:
            if path == "/dev/crash":
                os._exit(42)
            if path == "/dev/pressure":
                # A single fixed allocation per process bounds repeated calls.
                if self.pressure is None:
                    self.pressure = bytearray(8 * 1024 * 1024)
                    self.pressure[::4096] = bytes([1]) * 2048
                return 200, {**body, "held_bytes": len(self.pressure)}
            if path == "/dev/release":
                self.pressure = None
                return 200, {**body, "held_bytes": 0}
        return 404, {"error": "unknown endpoint"}


class Handler(BaseHTTPRequestHandler):
    def reply(self):
        code, body = self.server.application.handle(self.command, self.path)
        payload = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    do_GET = reply
    do_POST = reply


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["healthy", "slow-start", "broken-release"], default="healthy")
    parser.add_argument("--delay", type=int, default=5)
    parser.add_argument("--enable-dev-chaos", action="store_true")
    parser.add_argument("--listen", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    args = parser.parse_args()
    app = Application(args.mode, os.getenv("APP_VERSION", "dev"), args.delay, args.enable_dev_chaos)
    with HTTPServer((args.listen, args.port), Handler) as server:
        server.application = app
        server.serve_forever()


if __name__ == "__main__":
    main()
