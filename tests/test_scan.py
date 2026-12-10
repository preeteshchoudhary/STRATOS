import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "workers"))
from stratos_worker.scan import CommandFailed, OperationError, ScanRejected, scan_image


class ScanPolicy(unittest.TestCase):
    def test_findings_counted_without_disclosing_matches(self):
        report = {"Results": [{"Vulnerabilities": [{"VulnerabilityID": "CVE-2026-12345"}],
                               "Secrets": [{"Match": "sensitive-value"}]}]}
        with patch("stratos_worker.scan.run", side_effect=CommandFailed("trivy", 42, json.dumps(report).encode())):
            with self.assertRaises(OperationError) as caught:
                scan_image("image", {})
        self.assertIn("vulnerabilities=1, secret findings=1", str(caught.exception))
        self.assertNotIn("sensitive-value", str(caught.exception))

    def test_remediation_report_filters_fields_and_preserves_missing_fix(self):
        data = {"Results": [{"Vulnerabilities": [
                {"PkgName": "busybox", "InstalledVersion": "1.37-r2", "VulnerabilityID": "CVE-2026-12345", "Severity": "HIGH", "Description": "private"},
                {"PkgName": "openssl", "InstalledVersion": "3.0.0", "VulnerabilityID": "CVE-2026-99999", "Severity": "CRITICAL"}],
                "Secrets": [{"Match": "private"}]}]}
        rejection = ScanRejected(json.dumps(data).encode())
        self.assertEqual(rejection.packages[0]["FixedVersion"], "")
        self.assertEqual(rejection.packages[0]["PkgName"], "busybox")
        self.assertEqual(rejection.high_count, 1)
        self.assertEqual(rejection.critical_count, 1)
        self.assertEqual(rejection.secret_count, 1)
        self.assertNotIn("private", repr(rejection.packages))

    def test_scanner_failure_stays_closed(self):
        def fail(*args, stderr_sink, **kwargs):
            stderr_sink(b"x509: sensitive details")
            raise CommandFailed("trivy", 1, b"")
        with patch("stratos_worker.scan.run", side_effect=fail), self.assertRaisesRegex(OperationError, "scan incomplete"):
            scan_image("image", {})
