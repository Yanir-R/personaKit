"""Tests for scripts/audit_gate.py. Run: python3 -m unittest discover -s scripts -p 'test_audit_gate.py'"""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import audit_gate  # noqa: E402

TODAY = "2026-12-25"


def pip_report(*vulns, name="somepkg", skip_reason=None):
    dep = {"name": name, "version": "1.0.0", "vulns": [
        {"id": vid, "aliases": aliases, "fix_versions": ["1.0.1"], "description": "x"}
        for vid, aliases in vulns]}
    if skip_reason:
        dep = {"name": name, "skip_reason": skip_reason}
    return {"dependencies": [dep], "fixes": []}


def npm_report(*advisories):
    vulns = {}
    for name, ghsa, severity in advisories:
        vulns.setdefault(name, {"name": name, "severity": severity, "via": []})["via"].append(
            {"source": 1000, "name": name, "title": "t", "url": "https://github.com/advisories/" + ghsa,
             "severity": severity, "range": "<2"})
    # A package that is flagged only through a dependency path carries a string `via`.
    vulns["parent"] = {"name": "parent", "severity": "high", "via": [a[0] for a in advisories]}
    return {"auditReportVersion": 2, "vulnerabilities": vulns, "metadata": {}}


def exception(vid, package, expires, severity="high"):
    return {"id": vid, "package": package, "severity": severity, "reason": "not reachable", "expires": expires}


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write(self, name, data):
        path = os.path.join(self.tmp, name)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(data if isinstance(data, str) else json.dumps(data))
        return path

    def gate(self, pip=None, npm=None, exceptions=None):
        argv = ["--today", TODAY, "--exceptions",
                self.write("exc.json", {"exceptions": exceptions}) if exceptions is not None
                else os.path.join(self.tmp, "absent.json")]
        if pip is not None:
            argv += ["--pip-audit", self.write("pip.json", pip)]
        if npm is not None:
            argv += ["--npm-audit", self.write("npm.json", npm)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = audit_gate.main(argv)
        return code, out.getvalue()

    # The three cases the policy names.
    def test_an_unlisted_finding_fails(self):
        code, out = self.gate(pip=pip_report(("PYSEC-2026-1", ["CVE-2026-1"])))
        self.assertEqual(1, code, out)
        self.assertIn("FAIL: somepkg PYSEC-2026-1", out)

    def test_an_unexpired_exception_passes(self):
        code, out = self.gate(pip=pip_report(("PYSEC-2026-1", ["CVE-2026-1"])),
                              exceptions=[exception("CVE-2026-1", "SomePkg", "2027-01-10")])
        self.assertEqual(0, code, out)
        self.assertIn("excepted until 2027-01-10", out)

    def test_an_expired_exception_fails(self):
        code, out = self.gate(pip=pip_report(("PYSEC-2026-1", [])),
                              exceptions=[exception("PYSEC-2026-1", "somepkg", "2026-12-20")])
        self.assertEqual(1, code, out)
        self.assertIn("EXPIRED exception PYSEC-2026-1", out)

    def test_an_exception_on_its_expiry_date_no_longer_covers(self):
        code, out = self.gate(pip=pip_report(("PYSEC-2026-1", [])),
                              exceptions=[exception("PYSEC-2026-1", "somepkg", TODAY)])
        self.assertEqual(1, code, out)

    def test_an_exception_for_another_package_does_not_cover(self):
        code, out = self.gate(pip=pip_report(("PYSEC-2026-1", [])),
                              exceptions=[exception("PYSEC-2026-1", "otherpkg", "2027-01-10")])
        self.assertEqual(1, code, out)

    def test_an_expiry_exactly_thirty_days_out_is_accepted(self):
        # 2027-01-24 is 30 days after TODAY: the last date the cap allows.
        code, out = self.gate(pip=pip_report(("PYSEC-2026-1", [])),
                              exceptions=[exception("PYSEC-2026-1", "somepkg", "2027-01-24")])
        self.assertEqual(0, code, out)
        self.assertIn("excepted until 2027-01-24", out)

    def test_an_expiry_more_than_thirty_days_out_is_refused(self):
        # 2027-01-25 is 31 days after TODAY: one day past the cap.
        code, out = self.gate(pip=pip_report(), exceptions=[exception("X", "somepkg", "2027-01-25")])
        self.assertEqual(2, code, out)
        self.assertIn("more than 30 days", out)

    def test_a_malformed_exception_is_refused(self):
        bad = exception("X", "somepkg", "2027-01-10")
        del bad["reason"]
        code, out = self.gate(pip=pip_report(), exceptions=[bad])
        self.assertEqual(2, code, out)
        self.assertIn("missing reason", out)

    def test_a_clean_report_passes(self):
        code, out = self.gate(pip=pip_report(), npm={"vulnerabilities": {}, "metadata": {}})
        self.assertEqual(0, code, out)

    # Reports the gate must not read as clean.
    def test_an_empty_or_broken_report_is_an_error_not_a_pass(self):
        for broken in ("", "{not json", {"something": "else"}):
            code, out = self.gate(pip=broken)
            self.assertEqual(2, code, (broken, out))
        code, out = self.gate(npm={"error": {"code": "ENOAUDIT"}})
        self.assertEqual(2, code, out)

    def test_a_skipped_dependency_is_an_error(self):
        code, out = self.gate(pip=pip_report(skip_reason="not on PyPI"))
        self.assertEqual(2, code, out)

    # npm severities.
    def test_npm_high_and_critical_fail_and_moderate_does_not(self):
        code, out = self.gate(npm=npm_report(("a", "GHSA-aaaa-bbbb-cccc", "high"),
                                             ("b", "GHSA-dddd-eeee-ffff", "critical"),
                                             ("c", "GHSA-gggg-hhhh-iiii", "moderate")))
        self.assertEqual(1, code, out)
        self.assertIn("GHSA-aaaa-bbbb-cccc", out)
        self.assertIn("GHSA-dddd-eeee-ffff", out)
        self.assertNotIn("GHSA-gggg-hhhh-iiii", out)

    def test_npm_finding_excepted_by_its_ghsa(self):
        code, out = self.gate(npm=npm_report(("a", "GHSA-aaaa-bbbb-cccc", "high")),
                              exceptions=[exception("GHSA-aaaa-bbbb-cccc", "a", "2027-01-01")])
        self.assertEqual(0, code, out)

    def test_pnpm_report_is_read(self):
        report = {"advisories": {"1001": {"module_name": "a", "severity": "critical",
                                          "github_advisory_id": "GHSA-aaaa-bbbb-cccc", "url": "", "title": "t",
                                          "vulnerable_versions": "<2", "cves": []}},
                  "metadata": {}}
        self.assertEqual(1, self.gate(npm=report)[0])


class RepositoryExceptionsFileTest(unittest.TestCase):
    def test_the_committed_exceptions_file_is_valid(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        path = os.path.join(root, "security-exceptions.json")
        import datetime
        # Validated against its own earliest possible use: no entry may be malformed.
        # Expiry is checked by the gate itself in CI, against the real date.
        with open(path, encoding="utf-8") as handle:
            entries = json.load(handle)["exceptions"]
        for entry in entries:
            for field in audit_gate.REQUIRED_FIELDS:
                self.assertTrue(str(entry.get(field, "")).strip(), (entry, field))
            datetime.date.fromisoformat(entry["expires"])


if __name__ == "__main__":
    unittest.main()
