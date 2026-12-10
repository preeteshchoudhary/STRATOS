"""Dedicated rootless BuildKit worker. Each tool receives only its own credentials."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from tempfile import TemporaryDirectory
from uuid import UUID

from .process import OperationError, run
from .source import fetch
from .progress import Progress
from .scan import scan_image

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
REGISTRY = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]{1,5})?/[a-z0-9]+(?:[._/-][a-z0-9]+)*")


def image_repository(prefix, tenant, project):
    if not REGISTRY.fullmatch(prefix):
        raise OperationError("invalid registry prefix")
    return f"{prefix}/{UUID(tenant)}/{UUID(project)}"


def check_dockerfile(context, allowed_bases):
    path = context / "Dockerfile"
    if not path.is_file() or path.stat().st_size > 65536:
        raise OperationError("a bounded root Dockerfile is required")
    raw = path.read_bytes()
    lines = raw.decode("utf8").splitlines()
    count = 0
    for raw_line in lines:
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            if "=" in line:
                raise OperationError("Dockerfile parser directives are disabled")
            continue
        if "\\" in line or any(ord(ch) < 32 for ch in line):
            raise OperationError("use one Dockerfile instruction per line")
        instruction, space, value = line.partition(" ")
        inst = instruction.upper()
        value = value.strip()
        if not space or not value or value.startswith("--"):
            raise OperationError("unsupported Dockerfile instruction form")
        if inst == "FROM":
            if count or (value != "scratch" and (value not in allowed_bases or not DIGEST.fullmatch(value.rpartition("@")[2]))):
                raise OperationError("base must be scratch or an approved digest")
        elif not count or inst not in {"COPY","RUN","WORKDIR","USER","ENTRYPOINT","CMD","EXPOSE","ENV","LABEL"}:
            raise OperationError("unsupported Dockerfile instruction")
        count += 1
    if not count:
        raise OperationError("empty Dockerfile")
    return hashlib.sha256(raw).hexdigest()


def tool_environment():
    # Keys, database passwords and Git configuration never enter the build context.
    return {k: os.environ[k] for k in ("PATH","HOME","XDG_RUNTIME_DIR","DOCKER_CONFIG",
                                       "SSL_CERT_FILE","SSL_CERT_DIR","TRIVY_CACHE_DIR") if k in os.environ}


def build(job, report):
    if os.geteuid() == 0:
        raise OperationError("use a dedicated unprivileged build account")
    socket = Path(os.environ["STRATOS_BUILDKIT_SOCKET"])
    if not stat.S_ISSOCK(socket.stat().st_mode) or socket.stat().st_uid != os.geteuid():
        raise OperationError("expected a dedicated, user-owned BuildKit socket")
    repo = image_repository(os.environ["STRATOS_REGISTRY"], job["tenant_id"], job["project_id"])
    env = tool_environment()
    with TemporaryDirectory(dir=os.environ["STRATOS_BUILD_SCRATCH"]) as tmp:
        work = Path(tmp)
        report("FETCHING_SOURCE", "fetching approved commit")
        context, context_hash = fetch(work, job["repository"], job["commit_sha"])
        dockerfile_hash = check_dockerfile(context, set(os.environ.get("STRATOS_BASE_IMAGES","").split(",")))
        report("BUILDING", "verified exact Git tree and build policy")
        metadata = work / "metadata.json"
        progress = Progress(report)
        try:
            run(["buildctl","--addr","unix://" + str(socket),"build","--progress","rawjson","--frontend","dockerfile.v0",
                 "--local","context=" + str(context),"--local","dockerfile=" + str(context),
                 "--opt","force-network-mode=none","--no-cache","--metadata-file",str(metadata),
                 "--output",f"type=image,name={repo}:build-{UUID(job['id'])},push=true"],
                env=env, timeout=600, stderr_sink=progress.feed)
        except OperationError as exc:
            if progress.pending and not progress.discard:
                progress.line(bytes(progress.pending))
            if progress.failure:
                raise OperationError(f"{exc} ({progress.failure})") from exc
            raise
        digest = json.loads(metadata.read_text()).get("containerimage.digest","")
        if not DIGEST.fullmatch(digest):
            raise OperationError("builder returned no OCI manifest digest")
        immutable = repo + "@" + digest
        report("SCANNING", "builder published immutable image to staging registry")
        scan_image(immutable,env)
        sbom = run(["syft","registry:"+immutable,"-o","spdx-json"],env=env,timeout=180,maximum=4<<20)
        document = json.loads(sbom)
        if not document.get("spdxVersion"):
            raise OperationError("invalid SPDX evidence")
        report("SIGNING", "image passed scan and SPDX generation")
        signing_env = env.copy()
        if "COSIGN_PASSWORD" in os.environ:
            signing_env["COSIGN_PASSWORD"] = os.environ["COSIGN_PASSWORD"]
        key = os.environ["STRATOS_SIGNING_KEY"]
        signing_config = str(work / "offline-signing.json")
        run(["cosign","signing-config","create","--out",signing_config],env=env,timeout=30)
        run(["cosign","sign","--yes","--signing-config",signing_config,"--key",key,immutable],env=signing_env,timeout=120)
        return {"image": immutable, "evidence":{"commit":job["commit_sha"],"context_index_sha256":context_hash,
                "dockerfile_sha256":dockerfile_hash,"sbom_sha256":hashlib.sha256(sbom).hexdigest(),
                "sbom":document}}
