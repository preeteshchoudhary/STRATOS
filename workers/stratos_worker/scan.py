"""Scan an immutable image and expose only bounded, non-secret diagnostics."""
import json
import re

from .process import CommandFailed, OperationError, run


class ScanRejected(OperationError):
    """Only package remediation fields may leave the scanner process."""
    def __init__(self, raw):
        summary = finding_summary(raw)
        super().__init__("Scan policy rejected image: " + summary)
        self.summary = summary
        self.packages = []
        self.high_count = 0
        self.critical_count = 0
        self.secret_count = 0
        try:
            for result in json.loads(raw)["Results"]:
                self.secret_count += len(result.get("Secrets") or [])
                for item in result.get("Vulnerabilities") or []:
                    sev = str(item.get("Severity") or "").upper()
                    if sev == "CRITICAL":
                        self.critical_count += 1
                    elif sev == "HIGH":
                        self.high_count += 1
                    row = {}
                    for key in ("VulnerabilityID", "PkgName", "InstalledVersion", "FixedVersion", "Severity", "Status"):
                        value = item.get(key) or ""
                        row[key] = value if isinstance(value, str) and re.fullmatch(
                            r"[a-zA-Z0-9@/._,+:~^ =<>()|*-]{0,256}", value) else "[unavailable]"
                    self.packages.append(row)
        except (ValueError, TypeError, KeyError, AttributeError):
            self.packages.clear()


def finding_summary(raw):
    try:
        results = json.loads(raw)["Results"]
        counts = {"Vulnerabilities": 0, "Secrets": 0}
        cves = set()
        for result in results:
            for kind in counts:
                findings = result.get(kind) or []
                counts[kind] += len(findings)
                if kind == "Vulnerabilities":
                    for finding in findings:
                        identifier = finding.get("VulnerabilityID", "")
                        if re.fullmatch(r"CVE-\d{4}-\d{4,12}", identifier):
                            cves.add(identifier)
        examples = ", ".join(sorted(cves)[:5])
        return (f"HIGH/CRITICAL vulnerabilities={counts['Vulnerabilities']}, "
                f"secret findings={counts['Secrets']}" + (f" ({examples})" if examples else ""))
    except (ValueError, KeyError, TypeError, AttributeError):
        return "finding counts unavailable"


def scan_image(immutable, env):
    tail = bytearray()
    def diagnostic(chunk):
        tail.extend(chunk)
        del tail[:-8192]
    try:
        run(["trivy", "image", "--image-src", "remote", "--scanners", "vuln,secret",
             "--severity", "HIGH,CRITICAL", "--exit-code", "42", "--format", "json", immutable],
            env=env, timeout=300, maximum=8 << 20, stderr_sink=diagnostic)
    except CommandFailed as exc:
        if exc.code == 42:
            raise ScanRejected(exc.output) from None
        categories = ((b"x509:", "TLS certificate verification"),
                      (b"unauthorized", "registry authentication"),
                      (b"too many requests", "registry rate limit"),
                      (b"no space left", "scanner storage exhausted"),
                      (b"no such host", "DNS resolution"),
                      (b"failed to download", "scanner dependency download"),
                      (b"deadline exceeded", "scanner timeout"),
                      (b"manifest unknown", "image manifest lookup"))
        reason = next((label for marker, label in categories if marker in tail.lower()), "see VM scanner diagnostics")
        raise OperationError(f"Trivy execution failed (exit {exc.code}, {reason}); scan incomplete") from None
