"""Issue a repository-scoped build credential on the trusted GitHub App issuer."""
import argparse
import base64
from http.client import HTTPSConnection
import json
import os
from pathlib import Path
import subprocess
from tempfile import NamedTemporaryFile
import time

REPOSITORY = "preeteshchoudhary/stratos-sample-app"


def encode(value):
    return base64.urlsafe_b64encode(value).rstrip(b"=")


def issue(client, private_key, output):
    directory = output.parent
    if directory.stat().st_uid != os.getuid() or directory.stat().st_mode & 0o077:
        raise ValueError("output directory must be private and owned by the issuer")
    now = int(time.time())
    claims = {"iss": client, "iat": now - 60, "exp": now + 480}
    header = encode(b'{"alg":"RS256","typ":"JWT"}')
    payload = header + b"." + encode(json.dumps(claims).encode())
    signature = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(private_key)],
                               input=payload, capture_output=True, check=True).stdout
    jwt = (payload + b"." + encode(signature)).decode()
    headers = {"Authorization": "Bearer " + jwt, "User-Agent": "stratos-credential-issuer",
               "Accept": "application/vnd.github+json", "Content-Type": "application/json"}

    def request(method, path, expected, body=None):
        connection = HTTPSConnection("api.github.com", timeout=20)
        try:
            connection.request(method, path, body, headers)
            response = connection.getresponse()
            if response.status == 404 and path == f"/repos/{REPOSITORY}/installation":
                raise RuntimeError(
                    f"GitHub returned 404 for the app installation on {REPOSITORY}. "
                    "Open the GitHub App's Install App page. Install or configure it on "
                    "preeteshchoudhary, select stratos-sample-app, save, then retry."
                )
            if response.status != expected:
                raise RuntimeError(f"GitHub {method} {path} returned HTTP {response.status}")
            return json.loads(response.read())
        finally:
            connection.close()

    installation = request("GET", f"/repos/{REPOSITORY}/installation", 200)
    if installation["account"]["login"].lower() != REPOSITORY.split("/")[0]:
        raise ValueError("unexpected GitHub installation owner")
    body = {"repositories": [REPOSITORY.split("/")[1]], "permissions": {"contents": "read"}}
    result = request("POST", f"/app/installations/{int(installation['id'])}/access_tokens", 201,
                     json.dumps(body))
    repositories = result.get("repositories", [])
    permissions = result["permissions"]
    if ([r["full_name"].lower() for r in repositories] != [REPOSITORY]
            or repositories[0].get("private") is not True
            or permissions.get("contents") != "read"
            or any(k not in ("contents", "metadata") or v != "read" for k, v in permissions.items())):
        raise ValueError("GitHub response did not confirm the expected private repository and permissions")
    with NamedTemporaryFile(dir=directory, delete=False) as temp:
        path = Path(temp.name)
        try:
            temp.write(result["token"].encode("ascii") + b"\n")
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(path, output)
        finally:
            path.unlink(missing_ok=True)
    print(f"Read-only credential issued for {REPOSITORY}, expires {result['expires_at']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("client_id")
    parser.add_argument("app_key", type=Path)
    parser.add_argument("token_file", type=Path)
    args = parser.parse_args()
    try:
        issue(args.client_id, args.app_key, args.token_file)
    except RuntimeError as exc:
        parser.exit(1, f"{exc}\n")
