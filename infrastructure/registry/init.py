"""Generate private staging registry credentials once, outside the source tree."""
import argparse
import os
from pathlib import Path
import secrets
import subprocess
from tempfile import TemporaryDirectory


def generate(target):
    target = target.absolute()
    if target.exists():
        raise FileExistsError("registry state already exists; preserve it across restarts")
    with TemporaryDirectory(dir=target.parent) as tmp:
        state = Path(tmp) / "state"
        state.mkdir(mode=0o700)
        gateway = state / "gateway"
        gateway.mkdir()
        def openssl(*args):
            subprocess.run(["openssl",*args],cwd=state,check=True,stdout=subprocess.DEVNULL)
        (state/"server.ext").write_text("basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName=DNS:localhost,IP:127.0.0.1\n")
        openssl("req","-x509","-newkey","rsa:3072","-nodes","-sha256","-days","730",
                "-subj","/CN=STRATOS staging registry CA","-addext","basicConstraints=critical,CA:TRUE",
                "-addext","keyUsage=critical,keyCertSign,cRLSign","-keyout","ca.key","-out","ca.crt")
        openssl("req","-new","-newkey","rsa:2048","-nodes","-subj","/CN=localhost",
                "-keyout","gateway/server.key","-out","server.csr")
        openssl("x509","-req","-in","server.csr","-CA","ca.crt","-CAkey","ca.key","-CAcreateserial",
                "-days","180","-sha256","-extfile","server.ext","-out","gateway/server.crt")
        openssl("verify","-purpose","sslserver","-CAfile","ca.crt","gateway/server.crt")
        records = {}
        for account in ("builder","executor"):
            password = secrets.token_urlsafe(36)
            (state/(account+".password")).write_text(password+"\n")
            records[account] = subprocess.run(["htpasswd","-niB",account],input=password+"\n",
                text=True,capture_output=True,check=True).stdout.strip()+"\n"
        (gateway/"write.htpasswd").write_text(records["builder"])
        (gateway/"read.htpasswd").write_text(records["builder"]+records["executor"])
        # The private parent protects host access. The unprivileged gateway sees only this subdirectory.
        gateway.chmod(0o755)
        for file in gateway.iterdir():
            file.chmod(0o444)
        for file in state.iterdir():
            if file.is_file():
                file.chmod(0o600)
        state.rename(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state",type=Path)
    os.umask(0o077)
    generate(parser.parse_args().state)
