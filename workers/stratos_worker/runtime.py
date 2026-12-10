"""A single Linux node owns its rootless Docker daemon and loopback port bindings."""
from calendar import timegm
from datetime import datetime, timezone
import http.client
import json
import os
from pathlib import Path
import re
import stat
import time
from uuid import UUID

from .build import DIGEST, image_repository, tool_environment
from .process import CommandFailed, OperationError, run


# Independently pinned infrastructure image. Application images never supply relay code.
RELAY_IMAGE = "cgr.dev/chainguard/python@sha256:dbf4eef72b07e2112cc104eec4fed2ddf58d2a7e2e488283371f96bab9b94ae8"


def loopback_port(item, port):
    bindings = (item["NetworkSettings"].get("Ports") or {}).get(f"{port}/tcp") or []
    if len(bindings) != 1 or bindings[0].get("HostIp") != "127.0.0.1":
        raise OperationError(f"expected one loopback binding on {port}/tcp; observed {len(bindings)} bindings")
    value = int(bindings[0]["HostPort"])
    if not 1 <= value <= 65535:
        raise OperationError("invalid loopback port")
    return value


def labels(job):
    return {"stratos.managed": "true", "stratos.tenant": str(UUID(job["tenant_id"])),
            "stratos.project": str(UUID(job["project_id"])), "stratos.deployment": str(UUID(job["id"]))}


def owned(actual, expected):
    return all((actual or {}).get(k) == v for k, v in expected.items())


def resource_args(job):
    cpu, memory = job["cpu_millis"], job["memory_mib"]
    if not 10 <= cpu <= 8000 or not 16 <= memory <= 16384 or not 1 <= job["replicas"] <= 20:
        raise OperationError("invalid workload specification")
    return ["--cpus",f"{cpu / 1000:.3f}","--memory",f"{memory}m","--memory-swap",f"{memory}m",
            "--pids-limit","64","--read-only","--cap-drop","ALL","--security-opt","no-new-privileges",
            "--user","65532:65532","--tmpfs","/tmp:rw,noexec,nosuid,nodev,size=8m",
            "--log-driver","local","--log-opt","max-size=2m","--log-opt","max-file=2","--restart=no"]


class Engine:
    def __init__(self):
        socket = Path(os.environ["STRATOS_DOCKER_SOCKET"])
        if not stat.S_ISSOCK(socket.stat().st_mode) or socket.stat().st_uid != os.geteuid() or os.geteuid() == 0:
            raise OperationError("a dedicated rootless Docker socket is required")
        self.command = ["docker","--host","unix://"+str(socket)]
        info = json.loads(self.call("info","--format","{{json .}}"))
        if not any("name=rootless" in x for x in info["SecurityOptions"]):
            raise OperationError("node Docker daemon must be rootless")
        if str(info.get("CgroupVersion")) != "2" or not all(info.get(k) for k in ("MemoryLimit","CpuCfsQuota","PidsLimit","SwapLimit")):
            raise OperationError("CPU, memory, swap and PID enforcement are required")
        self.cpu = int(info["NCPU"]) * 1000
        self.memory = int(info["MemTotal"]) // (1 << 20)

    def call(self, *args, timeout=60, stderr_sink=None):
        return run(self.command + list(args), timeout=timeout, env=tool_environment(),
                   stderr_sink=stderr_sink).decode().strip()

    def start(self, identity, *, component):
        stderr = bytearray()

        def capture(chunk):
            stderr.extend(chunk[:max(0, 16384 - len(stderr))])

        try:
            self.call("container", "start", identity, stderr_sink=capture)
        except CommandFailed as exc:
            # The daemon may include credentials and arbitrary paths in errors.
            message = stderr.lower()
            categories = (
                ((b"address already in use", b"port is already allocated"), "loopback port already in use"),
                ((b"no space left", b"disk quota exceeded"), "runtime storage exhausted"),
                ((b"permission denied", b"operation not permitted"), "runtime permission denied"),
                ((b"failed to create endpoint", b"failed to program external connectivity",
                  b"failed to connect to rootlesskit", b"failed to add port"), "runtime networking setup failed"),
                ((b"cgroup",), "runtime cgroup setup failed"),
            )
            reason = next((label for markers, label in categories
                           if any(marker in message for marker in markers)), "unclassified Docker error")
            raise OperationError(f"{component} start failed (Docker exit {exc.code}): {reason}") from None

    def inspect(self, kind, identifier):
        return json.loads(self.call(kind,"inspect",identifier))[0]

    def existing(self, kind, name):
        args = [kind,"ls"]
        if kind == "container":
            args += ["-a"]
        ids = self.call(*args,"--no-trunc","--filter","name="+name,"--format","{{.ID}}").splitlines()
        for identity in ids:
            item = self.inspect(kind,identity)
            if item["Name"].lstrip("/") == name:
                return item
        return None

    def network(self, job, *, ingress=False):
        name = "stratos-" + str(UUID(job["id"]))
        expected = labels(job)
        if ingress:
            name += "-ingress"
            expected["stratos.role"] = "ingress"
        data = self.existing("network",name)
        if data is None:
            args = ["network","create","--driver","bridge"]
            args += ["--opt","com.docker.network.bridge.enable_ip_masquerade=false"] if ingress else ["--internal"]
            for key, value in expected.items():
                args += ["--label",key+"="+value]
            data = self.inspect("network",self.call(*args,name))
        if not owned(data.get("Labels"),expected) or data["Internal"] != (not ingress) or data["Driver"] != "bridge":
            raise OperationError("network ownership or isolation mismatch")
        if ingress and (data.get("Options") or {}).get("com.docker.network.bridge.enable_ip_masquerade") != "false":
            raise OperationError("unexpected ingress masquerade configuration")
        return data["Id"]

    def workload(self, job, index, network, digest, image_id, port, env_vars=None):
        expected = {**labels(job),"stratos.replica":str(index)}
        name = "stratos-" + str(UUID(job["id"])) + "-" + str(index)
        data = self.existing("container",name)
        if data is None:
            args = ["container","create","--name",name,"--network",network,"--pull","never",
                    *resource_args(job)]
            for key,value in expected.items():
                args += ["--label",key+"="+value]
            env_file = None
            try:
                if env_vars:
                    from tempfile import NamedTemporaryFile
                    with NamedTemporaryFile(mode="w", prefix="stratos-env-", delete=False) as tf:
                        os.fchmod(tf.fileno(), 0o600)
                        for ek, ev in sorted(env_vars.items()):
                            if "\n" not in str(ev) and "\r" not in str(ev) and "\x00" not in str(ev):
                                tf.write(f"{ek}={ev}\n")
                        env_file = Path(tf.name)
                    args += ["--env-file", str(env_file)]
                data = self.inspect("container",self.call(*args,digest))
            finally:
                if env_file is not None:
                    env_file.unlink(missing_ok=True)
        if not owned(data["Config"].get("Labels"),expected) or data["Image"] != image_id:
            raise OperationError("container ownership or image mismatch")
        identity = data["Id"]
        status = data["State"]["Status"]
        if status == "created":
            self.start(identity, component="workload replica")
        elif status != "running":
            raise OperationError("candidate container exited")
        data = self.inspect("container",identity)
        nets = data["NetworkSettings"]["Networks"]
        if not data["State"]["Running"] or {n["NetworkID"] for n in nets.values()} != {network}:
            raise OperationError("replica exited or is attached to an unexpected network")
        if any((data["NetworkSettings"].get("Ports") or {}).values()):
            raise OperationError("unexpected host port on isolated replica")
        endpoint = self.relay(job, index, network, port)
        return {"container": identity, "port": endpoint}

    def relay(self, job, index, internal, port):
        target = f"stratos-{UUID(job['id'])}-{index}"
        name = target + "-ingress"
        expected = {**labels(job), "stratos.role":"ingress", "stratos.replica":str(index)}
        ingress = self.network(job, ingress=True)
        data = self.existing("container",name)
        if data is None:
            args = ["container","create","--name",name,"--network",ingress,
                    "--publish","127.0.0.1::8080/tcp","--sysctl","net.ipv4.ip_forward=0",
                    "--entrypoint","python",
                    *resource_args({"cpu_millis":100,"memory_mib":64,"replicas":1})]
            for key,value in expected.items():
                args += ["--label",key+"="+value]
            code = Path(__file__).with_name("relay_server.py").read_text()
            data = self.inspect("container",self.call(*args,RELAY_IMAGE,"-I","-c",code,target,str(port)))
        if not owned(data["Config"].get("Labels"),expected) or data["Config"]["Image"] != RELAY_IMAGE:
            raise OperationError("ingress ownership or image mismatch")
        identity = data["Id"]
        networks = {n["NetworkID"] for n in data["NetworkSettings"]["Networks"].values()}
        # Created containers can have empty NetworkID until start. Start the
        # trusted listener first, then connect its application-side interface.
        if data["State"]["Status"] == "created":
            self.start(identity, component="private ingress relay")
            data = self.inspect("container",identity)
            networks = {n["NetworkID"] for n in data["NetworkSettings"]["Networks"].values()}
        if networks == {ingress}:
            self.call("network","connect",internal,identity)
            data = self.inspect("container",identity)
            networks = {n["NetworkID"] for n in data["NetworkSettings"]["Networks"].values()}
        if networks != {ingress,internal} or not data["State"]["Running"]:
            raise OperationError("unexpected ingress network or container state")
        return loopback_port(data,8080)

    def stop_replica(self, job, index):
        if not 0 <= index < job["replicas"]:
            raise OperationError("replica index outside deployment")
        name = f"stratos-{UUID(job['id'])}-{index}"
        expected = {**labels(job), "stratos.replica": str(index)}
        running = []
        for suffix in ("-ingress", ""):
            item = self.existing("container", name + suffix)
            if item is None:
                continue
            actual = item["Config"].get("Labels")
            if not owned(actual, expected) or (actual.get("stratos.role") == "ingress") != bool(suffix):
                raise OperationError("replica ownership mismatch")
            if item["State"]["Running"]:
                running.append(item["Id"])
        for identity in running:
            self.call("container", "stop", "--timeout", "10", identity, timeout=20)

    def cleanup(self, job):
        expected = labels(job)
        args = []
        for key,value in expected.items():
            args += ["--filter","label="+key+"="+value]
        for identity in self.call("container","ls","-a","--no-trunc",*args,"--format","{{.ID}}").splitlines():
            item = self.inspect("container",identity)
            if item["Id"] != identity or not owned(item["Config"].get("Labels"),expected):
                raise OperationError("cleanup ownership mismatch")
            self.call("container","rm","--force",identity)
        for suffix in ("-ingress", ""):
            net = self.existing("network","stratos-"+str(UUID(job["id"]))+suffix)
            if net:
                if not owned(net.get("Labels"),expected):
                    raise OperationError("cleanup network ownership mismatch")
                self.call("network","rm",net["Id"])

    def exited_replicas(self):
        observed = []
        identifiers = self.call("container", "ls", "-a", "--no-trunc",
                                "--filter", "label=stratos.managed=true",
                                "--format", "{{.ID}}").splitlines()
        for identity in identifiers:
            item = self.inspect("container", identity)
            if item["Id"] != identity:
                raise OperationError("replica inspection mismatch")
            parsed = replica_exit(item)
            if parsed:
                observed.append(parsed)
        return observed

    def restart_replica(self, deployment_id, index, role):
        if role not in ("", "ingress") or not isinstance(index, int) or index < 0 or index > 19:
            raise OperationError("replica restart target is invalid")
        suffix = "-ingress" if role == "ingress" else ""
        name = f"stratos-{UUID(deployment_id)}-{index}{suffix}"
        item = self.existing("container", name)
        if item is None:
            raise OperationError("owned replica container is absent")
        expected = {"stratos.managed": "true", "stratos.deployment": str(UUID(deployment_id)),
                    "stratos.replica": str(index)}
        actual = item["Config"].get("Labels") or {}
        if not owned(actual, expected) or (actual.get("stratos.role") == "ingress") != (role == "ingress"):
            raise OperationError("replica ownership mismatch")
        if item["State"]["Running"]:
            return loopback_port(item, 8080) if role == "ingress" else None
        if item["State"]["Status"] not in {"exited", "dead"}:
            raise OperationError("replica is not restartable")
        self.start(item["Id"], component="workload replica" if role == "" else "private ingress relay")
        if role == "ingress":
            refreshed = self.inspect("container", item["Id"])
            return loopback_port(refreshed, 8080)
        return None


def replica_exit(item):
    labels = (item.get("Config") or {}).get("Labels") or {}
    state = item.get("State") or {}
    if labels.get("stratos.managed") != "true" or state.get("Running") or state.get("Status") == "created":
        return None
    finished = state.get("FinishedAt") or ""
    if not finished or finished.startswith("0001"):
        return None
    deployment = labels.get("stratos.deployment") or ""
    index = labels.get("stratos.replica") or ""
    role = labels.get("stratos.role") or ""
    container = item.get("Id") or ""
    if role not in ("", "ingress") or not index.isdigit():
        return None
    try:
        UUID(deployment)
        identity = exit_identity(container, finished)
    except (ValueError, OperationError):
        return None
    return {"container": container, "finished_at": finished, "deployment": str(UUID(deployment)),
            "index": int(index), "role": role, "exit": identity}


def exit_identity(container_id, finished_at):
    if not re.fullmatch(r"[0-9a-f]{12,64}", container_id):
        raise OperationError("invalid container identity")
    matched = re.fullmatch(
        r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?Z", finished_at)
    if not matched:
        raise OperationError("invalid replica finish time")
    parts = [int(value) for value in matched.groups()[:6]]
    fraction = (matched.group(7) or "").ljust(9, "0")
    seconds = timegm(datetime(*parts, tzinfo=timezone.utc).utctimetuple())
    nanos = seconds * 1_000_000_000 + int(fraction)
    if nanos <= 0:
        raise OperationError("invalid replica finish time")
    identity = f"{container_id[:12]}:{nanos}"
    if not re.fullmatch(r"[0-9a-f]{12}:[0-9]{1,20}", identity):
        raise OperationError("invalid exit identity")
    return identity


def reconcile_exits(engine, query, node):
    """Restart an exited active replica, or leave rollback to the database."""
    try:
        observed = engine.exited_replicas()
    except OperationError as exc:
        print(f"replica observation skipped: {exc}", flush=True)
        return []
    outcomes = []
    for item in observed:
        action = query("SELECT observe_replica_exit(%s,%s,%s,%s)",
                       (node, item["deployment"], item["index"], item["exit"]))
        if action != "restart":
            outcomes.append(action)
            continue
        claim = query("SELECT claim_replica_restart(%s,%s,%s,%s)",
                      (node, item["deployment"], item["index"], item["exit"]))
        if claim != "claimed":
            if claim == "exhausted":
                outcomes.append(query(
                    "SELECT record_replica_restart_failure(%s,%s,%s,%s)",
                    (node, item["deployment"], item["index"], item["exit"])))
            else:
                outcomes.append(claim)
            continue
        try:
            new_port = engine.restart_replica(item["deployment"], item["index"], item["role"])
        except OperationError:
            outcomes.append(query(
                "SELECT record_replica_restart_failure(%s,%s,%s,%s)",
                (node, item["deployment"], item["index"], item["exit"])))
        else:
            if new_port is not None:
                query("SELECT update_replica_endpoint(%s,%s,%s,%s)",
                      (node, item["deployment"], item["index"], new_port))
            outcomes.append("restarted")
    return outcomes


def is_ready(endpoint):
    conn = http.client.HTTPConnection("127.0.0.1",endpoint["port"],timeout=1)
    try:
        conn.request("GET","/ready",headers={"Connection":"close"})
        return 200 <= conn.getresponse().status < 300
    except (OSError,http.client.HTTPException):
        return False
    finally:
        conn.close()


def prepare_release(engine, job, report):
    immutable = job["image_ref"]
    repo, separator, digest = immutable.rpartition("@")
    if not separator or repo != image_repository(os.environ["STRATOS_REGISTRY"],job["tenant_id"],job["project_id"]) or not DIGEST.fullmatch(digest):
        raise OperationError("runtime requires a tenant-owned immutable image")
    run(["cosign","verify","--key",os.environ["STRATOS_VERIFY_KEY"],"--insecure-ignore-tlog=true",immutable],
        env=tool_environment(),timeout=90)
    report("STARTING","signature verified for immutable image")
    engine.call("image","pull",immutable,timeout=180)
    image = engine.inspect("image",immutable)
    if immutable not in image["RepoDigests"] or image["Config"].get("Volumes"):
        raise OperationError("unexpected image identity or persistent volumes")
    network = engine.network(job)
    port = int(os.environ.get("STRATOS_APP_PORT","8081"))
    if not 1 <= port <= 65535:
        raise OperationError("invalid application port")
    return network, immutable, image["Id"], port


def launch(engine, job, report):
    network, immutable, image_id, port = prepare_release(engine, job, report)
    env_vars = job.get("env_vars") or None
    endpoints = [engine.workload(job,i,network,immutable,image_id,port,env_vars=env_vars) for i in range(job["replicas"])]
    report("VERIFYING","containers started; checking readiness")
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if all(is_ready(endpoint) for endpoint in endpoints):
            return {"endpoints":endpoints}
        time.sleep(0.5)
    raise OperationError("candidate readiness deadline exceeded")


def verified_local_image(item, manifest_digest, config_digest):
    """Bind one imported platform image to its verified manifest or configuration."""
    local_id = item.get("Id")
    if not all(DIGEST.fullmatch(value or "") for value in (manifest_digest, config_digest, local_id)):
        raise OperationError("missing or invalid SHA-256 image identifier")
    if local_id not in (manifest_digest, config_digest):
        raise OperationError(f"unrecognized local image ID {local_id}; signed manifest {manifest_digest}, signed config {config_digest}")
    if (item.get("Os"), item.get("Architecture")) != ("linux", "arm64"):
        raise OperationError(f"unexpected imported platform {item.get('Os')}/{item.get('Architecture')}; expected linux/arm64")
    config = item.get("Config")
    if not isinstance(config, dict):
        raise OperationError("imported image configuration missing")
    if config.get("Volumes"):
        raise OperationError("signed application declares persistent volumes")
    return local_id
