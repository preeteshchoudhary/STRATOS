"""Disposable loopback backends and router for end-to-end canary acceptance."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import subprocess
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class Handler(BaseHTTPRequestHandler):
    identity = "unknown"
    broken = False

    def do_GET(self):
        if self.path == "/ready":
            status = 200
        else:
            status = 503 if self.broken else 200
        body = json.dumps({"identity": self.identity, "status": status}).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


def backend(port, identity, broken=False):
    handler = type(identity, (Handler,), {"identity": identity, "broken": broken})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


class Edge(BaseHTTPRequestHandler):
    def forward(self):
        request = Request("http://127.0.0.1:18080" + self.path,
                          headers={"Host": self.headers.get("Host", "")},
                          method=self.command)
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        body = response.read()
        self.send_response(response.code)
        self.send_header("Content-Type", response.headers.get("Content-Type", "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = forward
    do_POST = forward

    def log_message(self, *_args):
        pass


backend(18081, "baseline")
backend(18082, "candidate")
backend(18083, "unhealthy-candidate", True)
edge = ThreadingHTTPServer(("0.0.0.0", 18079), Edge)
threading.Thread(target=edge.serve_forever, daemon=True).start()
process = subprocess.Popen([
    "/stratos-router", "-listen", "127.0.0.1:18080", "-routes", "/state/routes.json",
    "-ack", "/state/ack.json", "-metrics-file", "/state/metrics.json",
])
raise SystemExit(process.wait())
