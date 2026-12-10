# Phase 2 deployment acceptance

Run this exercise in a private staging environment. It creates an image in the configured registry and starts the requested replicas. Use a project dedicated to this test. A successful run leaves its healthy deployment running.

## Prepare the services

Start the existing control plane and expose the database on loopback for co-located workers.

```sh
docker compose -f docker-compose.yml -f workers/local-db.yml up -d --build api
```

The builder requires Git, buildctl, Trivy, Syft, Cosign, a dedicated rootless BuildKit service, quota-limited scratch space and write access to the staging registry. The executor requires a rootless Linux Docker daemon with cgroup v2, Docker CLI, Cosign and registry read access. Configure the scanner database and registry CA on the hosts. Use the corresponding signing and public verification keys. Keep the private key on the build side.

In each worker account, install the Python dependency in a virtual environment and set the module path.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r workers/requirements.txt
export PYTHONPATH="$PWD/workers"
```

Create a builder credential and enroll a runtime node with its allocatable capacity. Set NODE_ID to a stable UUID for the node and choose capacity values that leave room for the OS and daemon.

```sh
mkdir -m 700 -p .stratos-private
python3 scripts/enroll-worker.py build --credential-file .stratos-private/build.pgpass
python3 scripts/enroll-worker.py runtime --credential-file .stratos-private/runtime.pgpass \
  --node-id "$NODE_ID" --cpu-millis "$ALLOCATABLE_CPU_MILLIS" --memory-mib "$ALLOCATABLE_MEMORY_MIB"
```

Configure each worker with its own printed PGUSER and PGPASSFILE, PGDATABASE=stratos, and the reachable PGHOST and PGPORT. The loopback override defaults to port 55432. For separate hosts, use an authenticated private connection to PostgreSQL and a loopback tunnel to the API for the acceptance command.

| Worker | Environment |
| --- | --- |
| Both | STRATOS_REGISTRY, such as registry.internal/stratos, plus registry authentication |
| Build | STRATOS_BUILDKIT_SOCKET, STRATOS_BUILD_SCRATCH, STRATOS_SIGNING_KEY, COSIGN_PASSWORD for an encrypted key, STRATOS_BASE_IMAGES containing approved digest-pinned base references |
| Runtime | STRATOS_DOCKER_SOCKET, STRATOS_VERIFY_KEY, STRATOS_NODE_ID, STRATOS_NODE_STATE, STRATOS_APP_PORT (defaults to 8081) |

Run the matching command from each service account, then leave the workers running.

```sh
python -m stratos_worker.worker build --check && python -m stratos_worker.worker build
```

```sh
python -m stratos_worker.worker runtime --check && python -m stratos_worker.worker runtime
```

## Exercise an approved release

Create a tenant project and editor token using the README. Select a public GitHub repository containing a root Dockerfile that passes the build policy and serves GET /ready. Record the exact 40-character commit. Approve it from the control plane host.

```sh
docker compose run --rm -T --no-deps operator approve-source "$TENANT_SLUG" "$PROJECT_SLUG" "$GITHUB_OWNER_REPO" "$COMMIT"
```

On the enrolled runtime node, set STRATOS_API_TOKEN to the project editor credential, then run the acceptance command. It prints a request key before submission. Use the same key with --key when repeating an interrupted run for the same project and commit.

```sh
python -m stratos_worker.acceptance "$PROJECT_UUID" "$COMMIT"
```

The command follows the deployment to READY, compares its commit and spec version, verifies that the pulled image has the recorded registry digest, inspects each running replica's identity and restrictions, and sends an independent HTTP readiness probe to each loopback port. Save the final JSON as evidence. This check expects all replicas on the selected node.

## Private sample source

The reviewed fixture is in the private repository `preeteshchoudhary/stratos-sample-app` at `eef2e1277e3ca19467c703e69df8391ec1910b53`. Set STRATOS_GIT_REPOSITORY to that owner/repository and STRATOS_GIT_TOKEN_FILE to the absolute path of a builder-owned, mode 0600 file holding a short-lived installation token with contents-read permission on that repository. An external GitHub App installation or credential manager must supply and renew the token. It is used only for the matching HTTPS fetch. The sample's Dockerfile pins its Python base by digest. Include its full FROM reference in STRATOS_BASE_IMAGES.

### Issue a read-only credential

Install a dedicated GitHub App on the sample repository with Contents read permission.
On the trusted issuer, create an owner-only output directory and run the following command.
Keep the App key on the issuer. Deliver the resulting token file through the builder's private
credential manager and replace it before the printed expiry.

```sh
mkdir -p -m 700 "$HOME/.stratos-source"
python3 scripts/issue-sample-token.py "$GITHUB_APP_CLIENT_ID" "$GITHUB_APP_KEY_PATH" "$HOME/.stratos-source/token"
```

Set the builder's STRATOS_GIT_TOKEN_FILE to its local copy. To verify the complete authenticated
fetch from the builder, run the following from the STRATOS checkout with that variable set.

```sh
export STRATOS_GIT_REPOSITORY=preeteshchoudhary/stratos-sample-app
PYTHONPATH=workers python3 - <<'PY'
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from stratos_worker.source import fetch

with TemporaryDirectory() as tmp:
    _, digest = fetch(Path(tmp), os.environ["STRATOS_GIT_REPOSITORY"],
                      "eef2e1277e3ca19467c703e69df8391ec1910b53")
    print("Verified sample commit, source context SHA-256", digest)
PY
```

### Dedicated Multipass acceptance

From the Mac checkout, run `bash scripts/run-private-api-acceptance.sh`. Enter
the GitHub App client ID and the local path of its PEM when prompted. The runner
renews the builder's read-only token, stages the current worker code in the
service accounts, and starts temporary worker units against the verified VM
checkout. It uses a dedicated acceptance tenant and creates a fresh project on
each run. Worker database credentials persist across runs. The API token is
revoked on exit and the worker units stop. Successful replicas remain running
for inspection. The runner prints the Mac evidence path before starting the
workers.

Run the rejected-source check before renewing a previously issued installation
token. The runner first requires GitHub to return HTTP 401 for that saved
credential. An HTTP 401 confirms rejection. The original issuance expiry is
needed to distinguish an expired credential from a revoked one.

```sh
bash scripts/run-private-api-acceptance.sh --rejected-source --wait-for-expiry
bash scripts/run-private-api-acceptance.sh --wrong-key
bash scripts/run-private-api-acceptance.sh
```

The wrong-key check starts a temporary runtime worker configured with an
unrelated public key. It expects signing and image publication to have completed
and runtime verification to fail before container creation. The final invocation
uses the configured trust key and a fresh source credential to verify recovery
through a new deployment.
