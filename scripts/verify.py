"""Record a host-side verification run, including the first blocked check."""
from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def main():
    commands = [
        ("offline", [sys.executable,"-m","unittest","discover","-s","tests","-v"]),
        ("formal_canary", [sys.executable,"verification/canary_model.py"]),
        ("formal_placement", [sys.executable,"verification/placement_model.py"]),
        ("formal_recovery", [sys.executable,"verification/recovery_model.py"]),
        ("formal_autoscale", [sys.executable,"verification/autoscale_model.py"]),
        ("compose", ["docker","compose","config","--quiet"]),
        ("engine", ["docker","info","--format","{{.ServerVersion}}"]),
        ("go", ["docker","build","--target","verify","./control-plane"]),
        ("postgres_api", [sys.executable,"tests/acceptance.py"]),
    ]
    dest = ROOT / ".stratos-results" / (str(uuid4()) + ".json")
    dest.parent.mkdir(exist_ok=True)
    report = {"started_at":datetime.now(timezone.utc).isoformat(),"checks":[]}
    for name, command in commands:
        print(f"Running {name}",flush=True)
        try:
            code = subprocess.run(command,cwd=ROOT,timeout=1800).returncode
        except (OSError,subprocess.TimeoutExpired) as exc:
            print(str(exc),file=sys.stderr)
            code = 1
        report["checks"].append({"name":name,"exit_code":code})
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(json.dumps(report,indent=2)+"\n")
        tmp.replace(dest)
        if code:
            print(f"Stopped at {name}. Results: {dest}",flush=True)
            return code
    print(f"Verification passed. Results: {dest}",flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
