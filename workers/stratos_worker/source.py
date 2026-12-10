"""Materialize the exact approved Git tree, without checkout hooks or submodules."""
import hashlib
import os
from pathlib import Path, PurePosixPath
import shlex
import sys
import re

from .process import OperationError, run

REPO = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9][A-Za-z0-9_.-]{0,99}", re.ASCII)
COMMIT = re.compile(r"[a-f0-9]{40}", re.ASCII)
MAX_FILES, MAX_FILE, MAX_TREE = 2048, 16 << 20, 64 << 20


def git_env(home):
    return {"PATH": os.environ["PATH"], "HOME": str(home), "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": "https",
            "GIT_NO_REPLACE_OBJECTS": "1"}


def validated_url(repository, commit):
    if not REPO.fullmatch(repository) or not COMMIT.fullmatch(commit):
        raise OperationError("invalid approved source identity")
    return f"https://github.com/{repository}.git"


def fetch(workspace, repository, commit):
    url = validated_url(repository, commit)
    bare = workspace / "objects"
    env = git_env(workspace)
    run(["git", "init", "--bare", "--template=", str(bare)], env=env)
    auth = ["-c", "credential.helper="]
    if repository == os.environ.get("STRATOS_GIT_REPOSITORY"):
        token_file = os.environ.get("STRATOS_GIT_TOKEN_FILE", "")
        if not os.path.isabs(token_file):
            raise OperationError("private source requires an absolute credential file path")
        env.update(STRATOS_GIT_REPOSITORY=repository, STRATOS_GIT_TOKEN_FILE=token_file)
        helper = Path(__file__).with_name("git_credential.py").resolve()
        command = "!" + shlex.join([sys.executable, "-I", str(helper)])
        auth.extend(["-c", "credential.useHttpPath=true", "-c", "credential.helper=" + command])
    # A fixed POSIX wrapper caps every individual pack before Git reads its tree.
    # The build host also gives this directory a total filesystem quota.
    run(["/bin/sh", "-c", 'ulimit -f 262144 || exit 1; exec "$@"', "bounded-fetch",
         "git", "-C", str(bare), *auth, "-c", "http.followRedirects=false", "-c", "fetch.fsckObjects=true",
         "-c", "fetch.unpackLimit=1",
         "fetch", "--depth=1", "--no-tags", "--no-recurse-submodules", url, commit],
        env=env, timeout=90)
    return materialize(bare, commit, workspace / "context")


def materialize(bare, commit, target):
    if not COMMIT.fullmatch(commit):
        raise OperationError("invalid commit")
    git = ["git", "-C", str(bare)]
    env = git_env(target.parent)
    oid = run(git + ["rev-parse", "--verify", commit + "^{commit}"], env=env).decode().strip()
    if oid != commit:
        raise OperationError("commit verification failed")
    tree = run(git + ["ls-tree", "-rlz", "--full-tree", commit], env=env)
    entries = tree.rstrip(b"\0").split(b"\0") if tree else []
    if not entries or len(entries) > MAX_FILES:
        raise OperationError("source file count outside policy")
    target.mkdir(mode=0o700)
    total = 0
    context_hash = hashlib.sha256()
    for item in entries:
        metadata, raw_name = item.split(b"\t", 1)
        mode, kind, blob, raw_size = metadata.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise OperationError("symlinks and submodules are outside source policy")
        filename = raw_name.decode("ascii")
        parts = filename.split("/")
        if (PurePosixPath(filename).is_absolute() or len(filename) > 512 or
                any(part.lower() in {".git", ".", "..", ""} or
                    not re.fullmatch(r"[A-Za-z0-9_.@+ -]{1,128}", part) for part in parts)):
            raise OperationError("source path outside policy")
        size = int(raw_size)
        total += size
        if size > MAX_FILE or total > MAX_TREE:
            raise OperationError("source byte budget exceeded")
        data = run(git + ["cat-file", "blob", blob.decode()], maximum=size, env=env)
        if len(data) != size:
            raise OperationError("blob length mismatch")
        path = target.joinpath(*parts)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as dest:
            dest.write(data)
        path.chmod(0o755 if mode == b"100755" else 0o644)
        context_hash.update(item + b"\0")
    return target, context_hash.hexdigest()
