"""Git credential protocol helper for one approved private repository."""
import os
import re
import stat
import sys


def main():
    if sys.argv[1:] != ["get"]:
        return
    fields = {}
    for line in sys.stdin:
        if line == "\n":
            break
        name, sep, value = line.rstrip("\n").partition("=")
        if not sep or name in fields:
            return
        fields[name] = value
    if (fields.get("protocol") != "https" or fields.get("host") != "github.com"
            or fields.get("path") != os.environ["STRATOS_GIT_REPOSITORY"] + ".git"):
        return
    fd = os.open(os.environ["STRATOS_GIT_TOKEN_FILE"], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise SystemExit("private Git credential file must be owner-only")
        token = source.read(8193).removesuffix(b"\n")
        if not re.fullmatch(rb"[A-Za-z0-9._-]{16,8191}", token):
            raise SystemExit("invalid private Git credential file")
        sys.stdout.buffer.write(b"username=x-access-token\npassword=" + token + b"\n\n")


if __name__ == "__main__":
    main()
