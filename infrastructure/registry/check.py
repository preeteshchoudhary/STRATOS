"""Exercise the private registry through its TLS gateway from the VM."""
import argparse
import base64
import hashlib
from http.client import HTTPSConnection
from pathlib import Path
import secrets
import ssl
from urllib.parse import urlencode, urlsplit


def check(state):
    context = ssl.create_default_context(cafile=str(state / "ca.crt"))
    root = "/v2/stratos/acceptance/blobs/"
    credentials = {}
    for user in ("builder", "executor"):
        password = (state / (user + ".password")).read_text().strip()
        credentials[user] = base64.b64encode(f"{user}:{password}".encode()).decode()

    def request(method, path, expected, user=None, body=None):
        headers = {"Content-Type": "application/octet-stream"}
        if user:
            headers["Authorization"] = "Basic " + credentials[user]
        conn = HTTPSConnection("127.0.0.1", 5443, timeout=10, context=context)
        try:
            conn.request(method, path, body=body, headers=headers)
            response = conn.getresponse()
            if response.status != expected:
                raise RuntimeError(f"{method} as {user or 'anonymous'} returned {response.status}, expected {expected}")
            return response.getheader("Location"), response.read()
        finally:
            conn.close()

    request("GET", "/v2/", 401)
    request("GET", "/v2/", 200, "executor")
    request("POST", root + "uploads/", 401, "executor", b"")
    location, _ = request("POST", root + "uploads/", 202, "builder", b"")
    target = urlsplit(location or "")
    if target.scheme or target.netloc or not target.path.startswith(root + "uploads/"):
        raise RuntimeError("unexpected registry upload location")
    blob = secrets.token_bytes(32)
    digest = "sha256:" + hashlib.sha256(blob).hexdigest()
    query = "&".join(filter(None, (target.query, urlencode({"digest": digest}))))
    request("PUT", target.path + "?" + query, 201, "builder", blob)
    _, retrieved = request("GET", root + digest, 200, "executor")
    if retrieved != blob:
        raise RuntimeError("downloaded blob differs from upload")
    print("PASS registry TLS, anonymous rejection, executor write denial, builder upload and executor download")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    check(parser.parse_args().state)
