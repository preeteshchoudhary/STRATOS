"""Check the local worker toolchain before leasing durable work."""
import os
from pathlib import Path
import shutil
import stat
from tempfile import TemporaryDirectory
from uuid import UUID

from .build import REGISTRY, tool_environment
from .process import OperationError, run
from .runtime import Engine


def check(stage):
    tools = ("git", "buildctl", "trivy", "syft", "cosign") if stage == "build" else ("docker", "cosign")
    missing = [tool for tool in tools if not shutil.which(tool)]
    if missing:
        raise OperationError("missing worker tools: " + ", ".join(missing))
    if not REGISTRY.fullmatch(os.environ.get("STRATOS_REGISTRY", "")):
        raise OperationError("set STRATOS_REGISTRY to the private registry and namespace")
    if os.geteuid() == 0:
        raise OperationError("run the worker as its unprivileged service account")
    if stage == "runtime":
        UUID(os.environ["STRATOS_NODE_ID"])
        if not Path(os.environ["STRATOS_VERIFY_KEY"]).is_file():
            raise OperationError("runtime verification key unavailable")
        Engine()  # Validate the configured daemon and resource enforcement before leasing jobs.
        return
    socket = Path(os.environ["STRATOS_BUILDKIT_SOCKET"])
    info = socket.stat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.geteuid():
        raise OperationError("expected a user-owned BuildKit socket")
    with TemporaryDirectory(dir=os.environ["STRATOS_BUILD_SCRATCH"]):
        pass
    if not Path(os.environ["STRATOS_SIGNING_KEY"]).is_file():
        raise OperationError("build signing key unavailable")
    workers = run(["buildctl", "--addr", "unix://" + str(socket), "debug", "workers", "--format", "{{range .}}{{println .ID}}{{end}}"],
                  env=tool_environment(), timeout=10)
    if not workers.strip():
        raise OperationError("BuildKit reports no available workers")
