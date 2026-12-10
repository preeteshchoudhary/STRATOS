"""Project BuildKit raw JSON down to bounded, tenant-safe vertex events."""
import json
import re


class Progress:
    def __init__(self, report, limit=128):
        self.report = report
        self.limit = limit
        self.pending = bytearray()
        self.discard = False
        self.seen = set()
        self.failure = None

    def classify_failure(self, message):
        # Only fixed categories reach tenant events. BuildKit messages may contain credentials.
        message = message.lower()
        causes = (
            (("x509:",), "TLS certificate verification failed"),
            (("no such host", "server misbehaving", "temporary failure in name resolution"), "DNS resolution failed"),
            (("429", "toomanyrequests", "too many requests"), "registry rate limit"),
            (("401 unauthorized", "403 forbidden", "insufficient_scope", "authorization failed", "no basic auth credentials", "authentication required"), "registry authorization failed"),
            (("connection refused",), "connection refused"),
            (("i/o timeout", "deadline exceeded", "tls handshake timeout"), "network or service timeout"),
            (("http response to https client", "client sent an http request to an https server"), "registry protocol mismatch"),
            (("no space left", "disk quota exceeded"), "build storage exhausted"),
            (("operation not permitted", "permission denied"), "permission denied"),
            (("manifest unknown", "not found"), "referenced resource missing"),
            (("unsupported", "unknown flag", "invalid progress"), "unsupported build option or feature"),
        )
        reason = next((label for words, label in causes if any(word in message for word in words)), None)
        phase = next((label for word, label in (
            ("failed to push", "image push"), ("failed to fetch anonymous token", "base registry token request"),
            ("failed to resolve source metadata", "base image resolution"),
            ("failed to copy", "content transfer")) if word in message), None)
        if reason or phase:
            self.failure = ": ".join(x for x in (phase, reason) if x)

    def feed(self, data):
        for part in data.splitlines(keepends=True):
            complete = part.endswith(b"\n")
            if not self.discard:
                if len(self.pending) + len(part) > 65536:
                    self.discard = True
                    self.pending.clear()
                else:
                    self.pending.extend(part)
            if complete:
                if not self.discard:
                    self.line(bytes(self.pending))
                self.pending.clear()
                self.discard = False

    def line(self, raw):
        try:
            message = json.loads(raw)
        except (ValueError, RecursionError):
            if raw.lower().startswith((b"error:", b"failed to ")):
                self.classify_failure(raw.decode("utf-8", errors="replace"))
            return
        if not isinstance(message, dict):
            return
        vertices = message.get("vertexes", message.get("Vertexes"))
        if not isinstance(vertices, list):
            return
        for vertex in vertices:
            if not isinstance(vertex, dict):
                continue
            vertex = {k.lower(): v for k, v in vertex.items()}
            if isinstance(vertex.get("error"), str) and vertex["error"]:
                self.classify_failure(vertex["error"])
            if len(self.seen) >= self.limit:
                continue
            digest = vertex.get("digest")
            if not isinstance(digest,str) or not re.fullmatch(r"sha256:[a-f0-9]{64}",digest):
                continue
            if vertex.get("completed"):
                status = "cached" if vertex.get("cached") else "completed"
            elif vertex.get("started"):
                status = "started"
            else:
                continue
            item = (digest,status)
            if item not in self.seen:
                self.seen.add(item)
                self.report("BUILD_PROGRESS",f"vertex {digest} {status}")
