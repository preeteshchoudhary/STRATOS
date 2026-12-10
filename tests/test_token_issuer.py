import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location("issuer", Path(__file__).resolve().parents[1] /
                                              "scripts/issue-sample-token.py")
issuer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(issuer)


class SampleTokenIssuer(unittest.TestCase):
    def exercise(self, output, permissions):
        repo = issuer.REPOSITORY
        responses = [
            (200, {"account": {"login": repo.split("/")[0]}, "id": 123}),
            (201, {"permissions": permissions, "token": "synthetic_test_value",
                   "repositories": [{"full_name": repo, "private": True}], "expires_at": "test"}),
        ]
        connection = MagicMock()
        connection.getresponse.side_effect = [
            MagicMock(status=status, read=lambda value=value: json.dumps(value).encode())
            for status, value in responses
        ]
        with patch.object(issuer, "HTTPSConnection", return_value=connection), patch.object(
                issuer.subprocess, "run", return_value=MagicMock(stdout=b"synthetic-signature")):
            issuer.issue("test", Path("example"), output)
        self.assertEqual(json.loads(connection.request.call_args.args[2]), {
            "repositories": ["stratos-sample-app"], "permissions": {"contents": "read"}})

    def test_atomic_read_only_credential(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "token"
            self.exercise(output, {"contents": "read", "metadata": "read"})
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.assertEqual(output.read_text(), "synthetic_test_value\n")

    def test_excess_permissions_preserve_previous_token(self):
        with TemporaryDirectory() as directory:
            output = Path(directory) / "token"
            output.write_text("previous")
            with self.assertRaises(ValueError):
                self.exercise(output, {"contents": "write"})
            self.assertEqual(output.read_text(), "previous")
