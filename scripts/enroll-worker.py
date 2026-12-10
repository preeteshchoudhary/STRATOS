"""Create a least-privilege worker login and a private pgpass file."""
import argparse
import os
from pathlib import Path
import secrets
import subprocess
import sys
from uuid import UUID, uuid4


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage",choices=["build","runtime"])
    parser.add_argument("--credential-file",required=True,type=Path)
    parser.add_argument("--node-id",type=UUID)
    parser.add_argument("--cpu-millis",type=int)
    parser.add_argument("--memory-mib",type=int)
    args = parser.parse_args()
    if args.stage == "runtime":
        if not args.node_id or not args.cpu_millis or not args.memory_mib or min(args.cpu_millis,args.memory_mib)<1:
            parser.error("runtime enrollment requires node id and positive allocatable CPU and memory")
    login = "stratos_w_" + uuid4().hex
    password = secrets.token_hex(32)
    role = "stratos_builder" if args.stage == "build" else "stratos_executor"
    statements = ["BEGIN;",f"CREATE ROLE {login} LOGIN PASSWORD '{password}' IN ROLE {role};"]
    if args.stage == "runtime":
        statements.append("INSERT INTO execution_nodes(id,login_name,cpu_millis,memory_mib) "
                          f"VALUES('{args.node_id}','{login}',{args.cpu_millis},{args.memory_mib});")
    statements.append("COMMIT;")
    # Write under O_EXCL before committing so a login can never overwrite a credential.
    fd = os.open(args.credential_file,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600)
    with os.fdopen(fd,"w") as output:
        output.write(f"*:*:stratos:{login}:{password}\n")
        output.flush()
        os.fsync(output.fileno())
    proc = subprocess.run(["docker","compose","exec","-T","postgres","psql","-Xq","-v","ON_ERROR_STOP=1",
                           "-U","stratos_owner","-d","stratos"],input="\n".join(statements),text=True,
                          stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
    if proc.returncode:
        raise SystemExit(f"enrollment failed or its outcome is uncertain; check database role {login} before retrying")
    print(f"PGUSER={login}")
    print(f"PGPASSFILE={args.credential_file.resolve()}")


if __name__ == "__main__":
    main()
