import os
from pathlib import Path
import shutil
import ssl
import subprocess
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which("htpasswd") and shutil.which("openssl"), "requires Apache htpasswd and OpenSSL")
class RegistryBootstrap(unittest.TestCase):
    def test_tls_credentials_and_reinitialization(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp)/"private"
            command = ["python3",str(ROOT/"infrastructure/registry/init.py"),str(state)]
            subprocess.run(command,check=True,capture_output=True)
            crt = state/"gateway/server.crt"
            ctx = ssl.create_default_context(cafile=str(state/"ca.crt"))
            ctx.load_cert_chain(str(crt),str(state/"gateway/server.key"))
            # Verify the SAN on the actual generated certificate.
            import _ssl
            san = _ssl._test_decode_cert(str(crt))["subjectAltName"]
            self.assertIn(("IP Address","127.0.0.1"),san)
            self.assertIn(("DNS","localhost"),san)
            orig = (state/"builder.password").read_text()
            self.assertEqual(state.stat().st_mode & 0o777,0o700)
            self.assertEqual((state/"builder.password").stat().st_mode & 0o777,0o600)
            for account in ("builder","executor"):
                password = (state/(account+".password")).read_text()
                for group in ("read","write"):
                    result = subprocess.run(["htpasswd","-vi",str(state/"gateway"/(group+".htpasswd")),account],
                                            input=password,text=True,capture_output=True)
                    self.assertEqual(result.returncode==0,group=="read" or account=="builder")
            self.assertNotEqual(subprocess.run(command,capture_output=True).returncode,0)
            self.assertEqual(orig,(state/"builder.password").read_text())
