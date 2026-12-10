"""Fetch the Linux ARM64 worker tools inside the dedicated staging VM."""
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
from tempfile import NamedTemporaryFile, TemporaryDirectory

# Each pattern selects one upstream release artifact for this VM architecture.
TOOLS = {
    "moby/buildkit": ("buildkit-v{}.linux-arm64.tar.gz", ("buildkitd", "buildctl", "buildkit-runc")),
    "aquasecurity/trivy": ("trivy_{}_Linux-ARM64.tar.gz", ("trivy",)),
    "anchore/syft": ("syft_{}_linux_arm64.tar.gz", ("syft",)),
    "sigstore/cosign": ("cosign-linux-arm64", ("cosign",)),
}


def download(url, dest):
    cmd = ["curl", "--fail", "--location", "--silent", "--show-error",
                    "--proto", "=https", "--proto-redir", "=https", "--retry", "3",
                    "--connect-timeout", "20", "--speed-time", "60", "--speed-limit", "1024",
                    "--max-time", "600", "--output", str(dest), url]
    with subprocess.Popen(cmd) as proc:
        try:
            while True:
                try:
                    code = proc.wait(timeout=10)
                    break
                except subprocess.TimeoutExpired:
                    size = dest.stat().st_size if dest.exists() else 0
                    print(f"  Downloading {url.rsplit('/', 1)[-1]}: {size / (1 << 20):.1f} MiB", flush=True)
            if code:
                raise RuntimeError(f"curl exited {code} fetching {url}")
        finally:
            if proc.poll() is None:
                proc.kill()


def resolve(repo, pattern, directory):
    metadata = directory / "release.json"
    download(f"https://api.github.com/repos/{repo}/releases/latest", metadata)
    release = json.loads(metadata.read_bytes())
    tag = release["tag_name"]
    if release["draft"] or release["prerelease"] or not re.fullmatch(r"v\d+\.\d+\.\d+", tag):
        raise ValueError(f"unexpected release for {repo}: {tag}")
    name = pattern.format(tag[1:])
    asset, = [a for a in release["assets"] if a["name"] == name]
    return {"tag": tag, "digest": asset["digest"]}


def checksum(path):
    with path.open("rb") as source:
        return "sha256:" + hashlib.file_digest(source, "sha256").hexdigest()


def stage(repo, pattern, binaries, pin, directory, cache=None):
    tag, digest = pin["tag"], pin["digest"]
    if not re.fullmatch(r"v\d+\.\d+\.\d+", tag) or not re.fullmatch(r"sha256:[a-f0-9]{64}", digest or ""):
        raise ValueError(f"invalid version or missing release digest for {repo}")
    name = pattern.format(tag[1:])
    archive = directory / name
    print(f"Checking {repo} {tag} ({name})", flush=True)
    cached = cache / digest[7:] if cache else None
    if cached and cached.exists() and checksum(cached) == digest:
        archive = cached
        print("  Reusing verified download", flush=True)
    else:
        with NamedTemporaryFile(dir=cache or directory, delete=False) as file:
            partial = Path(file.name)
        try:
            download(f"https://github.com/{repo}/releases/download/{tag}/{name}", partial)
            if checksum(partial) != digest:
                raise ValueError(f"digest mismatch for {repo}")
            archive = cached or archive
            partial.replace(archive)
        finally:
            partial.unlink(missing_ok=True)
    print(f"  Verified {repo}; preparing binaries", flush=True)
    if name.endswith(".tar.gz"):
        with tarfile.open(archive, "r:gz") as bundle:
            for binary in binaries:
                entry, = [e for e in bundle.getmembers() if e.isfile() and Path(e.name).name == binary]
                with bundle.extractfile(entry) as source, (directory / binary).open("xb") as dest:
                    shutil.copyfileobj(source, dest)
    else:
        shutil.copyfile(archive, directory / binaries[0])
    for binary in binaries:
        with (directory / binary).open("rb") as stream:
            header = stream.read(20)
        if header[:6] != b"\x7fELF\x02\x01" or header[18:20] != b"\xb7\x00":
            raise ValueError(f"{binary} is not a Linux ARM64 executable")


def main():
    state = Path("/var/lib/stratos-toolchain")
    lock = state / "arm64-releases.json"
    cache = Path.home() / ".cache/stratos-worker-tools"
    cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    with TemporaryDirectory() as tmp:
        directory = Path(tmp)
        pins = json.loads(lock.read_bytes()) if lock.exists() else {
            repo: resolve(repo, pattern, directory) for repo, (pattern, _) in TOOLS.items()}
        for repo, (pattern, binaries) in TOOLS.items():
            stage(repo, pattern, binaries, pins[repo], directory, cache)
        for _, binaries in TOOLS.values():
            for binary in binaries:
                subprocess.run(["sudo", "-n", "install", "-m", "0755", directory / binary,
                                "/usr/local/bin/" + binary], check=True)
        new_lock = directory / "pins"
        new_lock.write_text(json.dumps(pins, indent=2) + "\n")
        subprocess.run(["sudo", "-n", "install", "-d", state], check=True)
        subprocess.run(["sudo", "-n", "install", "-m", "0644", new_lock, lock], check=True)


if __name__ == "__main__":
    main()
