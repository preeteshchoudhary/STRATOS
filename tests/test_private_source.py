import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest


class PrivateSource(unittest.TestCase):
    def test_git_credential_scope_and_permissions(self):
        with tempfile.TemporaryDirectory() as tmp:
            token = Path(tmp) / "token"
            token.write_text("synthetic_test_value_only\n")
            token.chmod(0o600)
            repo = "preeteshchoudhary/stratos-sample-app"
            helper = Path(__file__).resolve().parents[1] / "workers/stratos_worker/git_credential.py"
            env = {"PATH":os.environ["PATH"], "HOME":tmp, "GIT_TERMINAL_PROMPT":"0",
                   "GIT_CONFIG_NOSYSTEM":"1", "GIT_CONFIG_GLOBAL":os.devnull,
                   "STRATOS_GIT_REPOSITORY":repo, "STRATOS_GIT_TOKEN_FILE":str(token)}
            def fill(host, path):
                return subprocess.run(["git","-c","credential.helper=", "-c","credential.useHttpPath=true",
                    "-c","credential.helper=!" + shlex.join([sys.executable,"-I",str(helper)]),"credential","fill"],
                    input=f"protocol=https\nhost={host}\npath={path}.git\n\n",text=True,
                    cwd=tmp,env=env,capture_output=True,timeout=5)
            self.assertIn("password=synthetic_test_value_only",fill("github.com",repo).stdout)
            for host,path in [("other.example",repo),("github.com","other/sample")]:
                result = fill(host,path)
                self.assertNotEqual(result.returncode,0)
                self.assertNotIn("synthetic_test_value",result.stdout+result.stderr)
            token.chmod(0o644)
            self.assertNotEqual(fill("github.com",repo).returncode,0)
