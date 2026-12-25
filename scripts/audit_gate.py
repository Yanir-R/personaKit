#!/usr/bin/env python3
"""Known-vulnerabilities gate: fail on findings that are neither fixed nor excepted.

Reads the JSON reports the audit tools write, and the repository's
security-exceptions.json, and exits 1 when any counted finding is not covered by
an unexpired exception.

    pip-audit ... -f json -o report.json           ->  --pip-audit report.json
    npm audit --omit=dev --json > report.json      ->  --npm-audit report.json
    pnpm audit --prod --json > report.json         ->  --npm-audit report.json

What counts:
  - npm/pnpm: advisories rated high or critical. Run the tool on production
    dependencies only (--omit=dev / --prod); this script cannot tell them apart.
  - pip-audit: every finding. Its PyPI vulnerability service reports no
    severity, so the gate cannot tell high from low and refuses them all.

security-exceptions.json (at the repository root):

    {"exceptions": [{"id": "GHSA-xxxx-xxxx-xxxx", "package": "name",
                     "severity": "high", "reason": "why it is not reachable or
                     cannot be fixed yet", "expires": "YYYY-MM-DD"}]}

An exception covers a finding when the package matches and the id matches the
finding's id or one of its aliases. On its expiry date and after, it covers
nothing, so the gate fails again and someone has to look. An expiry more than
MAX_DAYS ahead is refused outright. Standard library only.
"""

import argparse
import datetime
import json
import os
import re
import sys

MAX_DAYS = 30
COUNTED_SEVERITIES = {"high", "critical"}
REQUIRED_FIELDS = ("id", "package", "severity", "reason", "expires")
_GHSA = re.compile(r"GHSA(-[0-9a-z]{4}){3}", re.IGNORECASE)


class GateError(Exception):
    """A report or the exceptions file cannot be read as written; the gate fails."""


def _normalize_package(name):
    return re.sub(r"[-_.]+", "-", str(name)).lower()


def _load_json(path, what):
    try:
        with open(path, encoding="utf-8") as handle:
            text = handle.read()
    except OSError as exc:
        raise GateError(f"{what} could not be read ({path}): {exc}") from exc
    if not text.strip():
        raise GateError(f"{what} is empty ({path}): did the audit tool run?")
    try:
        return json.loads(text)
    except ValueError as exc:
        raise GateError(f"{what} is not JSON ({path}): {exc}") from exc


def load_exceptions(path, today):
    """Return the exceptions, each with a parsed `expires` date. A missing file
    means no exceptions. A malformed entry, or an expiry too far out, is an error."""
    if not os.path.exists(path):
        return []
    data = _load_json(path, "exceptions file")
    entries = data.get("exceptions") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise GateError(f'{path}: expected {{"exceptions": [...]}}')
    out = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise GateError(f"{path}: exception #{index} is not an object")
        missing = [field for field in REQUIRED_FIELDS if not str(entry.get(field, "")).strip()]
        if missing:
            raise GateError(f"{path}: exception #{index} is missing {', '.join(missing)}")
        try:
            expires = datetime.date.fromisoformat(str(entry["expires"]))
        except ValueError:
            raise GateError(f"{path}: exception {entry['id']} has expires {entry['expires']!r}, not YYYY-MM-DD") from None
        if (expires - today).days > MAX_DAYS:
            raise GateError(f"{path}: exception {entry['id']} expires {expires}, more than {MAX_DAYS} days after {today}")
        item = dict(entry)
        item["expires"] = expires
        out.append(item)
    return out


def pip_audit_findings(report, source):
    """Every vulnerability in a pip-audit JSON report. A dependency pip-audit
    skipped could not be checked, which is an error, not a pass."""
    deps = report.get("dependencies") if isinstance(report, dict) else None
    if not isinstance(deps, list):
        raise GateError(f"{source}: not a pip-audit JSON report (no dependencies list)")
    findings = []
    for dep in deps:
        if dep.get("skip_reason"):
            raise GateError("{}: pip-audit skipped {}: {}".format(source, dep.get("name"), dep["skip_reason"]))
        for vuln in dep.get("vulns") or []:
            findings.append({
                "id": vuln.get("id", ""),
                "aliases": list(vuln.get("aliases") or []),
                "package": dep.get("name", ""),
                "severity": "unrated",
                "detail": "{} {}, fixed in {}".format(dep.get("name"), dep.get("version"),
                                                  ", ".join(vuln.get("fix_versions") or []) or "no release"),
                "source": source,
            })
    return findings


def npm_audit_findings(report, source):
    """High and critical advisories in an npm (v7+) or pnpm audit JSON report."""
    if not isinstance(report, dict):
        raise GateError(f"{source}: not an audit JSON report")
    if report.get("error"):
        raise GateError("{}: the audit tool reported an error: {}".format(source, report["error"]))
    findings = []
    if isinstance(report.get("vulnerabilities"), dict):  # npm 7+
        for name, entry in report["vulnerabilities"].items():
            for via in entry.get("via") or []:
                if not isinstance(via, dict):
                    continue  # a dependency path; the advisory itself is listed under its own package
                severity = str(via.get("severity", "")).lower()
                url = str(via.get("url", ""))
                match = _GHSA.search(url)
                advisory = match.group(0) if match else str(via.get("source", ""))
                findings.append({
                    "id": advisory, "aliases": [str(via.get("source", "")), url],
                    "package": via.get("name") or name, "severity": severity,
                    "detail": "{} ({})".format(via.get("title", ""), via.get("range", "")),
                    "source": source,
                })
    elif isinstance(report.get("advisories"), dict):  # pnpm
        for key, adv in report["advisories"].items():
            url = str(adv.get("url", ""))
            ghsa = adv.get("github_advisory_id") or (_GHSA.search(url).group(0) if _GHSA.search(url) else key)
            findings.append({
                "id": ghsa, "aliases": [str(key), url] + list(adv.get("cves") or []),
                "package": adv.get("module_name", ""), "severity": str(adv.get("severity", "")).lower(),
                "detail": "{} ({})".format(adv.get("title", ""), adv.get("vulnerable_versions", "")),
                "source": source,
            })
    elif "metadata" not in report:
        raise GateError(f"{source}: not an npm or pnpm audit JSON report")
    # The same advisory can be listed under several packages' `via`; count it once.
    unique = {}
    for finding in findings:
        if finding["severity"] in COUNTED_SEVERITIES:
            unique[(finding["id"], _normalize_package(finding["package"]))] = finding
    return list(unique.values())


def _covers(exception, finding):
    if _normalize_package(exception["package"]) != _normalize_package(finding["package"]):
        return False
    wanted = str(exception["id"]).strip().upper()
    return wanted in {str(name).strip().upper() for name in [finding["id"]] + finding["aliases"] if name}


def evaluate(findings, exceptions, today):
    """Split findings into (failing, excepted). An exception covers a finding
    only while today is before its expiry date."""
    failing, excepted = [], []
    for finding in findings:
        live = [e for e in exceptions if _covers(e, finding) and today < e["expires"]]
        (excepted if live else failing).append((finding, live[0] if live else None))
    return failing, excepted


def main(argv=None):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--pip-audit", action="append", default=[], metavar="FILE")
    parser.add_argument("--npm-audit", action="append", default=[], metavar="FILE")
    parser.add_argument("--exceptions", default=os.path.join(root, "security-exceptions.json"))
    parser.add_argument("--today", help="YYYY-MM-DD (tests only); default: today, UTC")
    args = parser.parse_args(argv)
    if not args.pip_audit and not args.npm_audit:
        parser.error("give at least one --pip-audit or --npm-audit report")
    today = (datetime.date.fromisoformat(args.today) if args.today
             else datetime.datetime.now(datetime.timezone.utc).date())
    try:
        exceptions = load_exceptions(args.exceptions, today)
        findings = []
        for path in args.pip_audit:
            findings += pip_audit_findings(_load_json(path, "pip-audit report"), path)
        for path in args.npm_audit:
            findings += npm_audit_findings(_load_json(path, "audit report"), path)
    except GateError as exc:
        print(f"AUDIT GATE ERROR: {exc}")
        return 2
    for exception in exceptions:
        if today >= exception["expires"]:
            print(f"EXPIRED exception {exception['id']} ({exception['package']}), "
                  f"expired {exception['expires']}: it covers nothing now.")
    failing, excepted = evaluate(findings, exceptions, today)
    for finding, exception in excepted:
        print(f"excepted until {exception['expires']}: {finding['package']} {finding['id']} "
              f"[{finding['severity']}] -- {exception['reason']}")
    for finding, _ in failing:
        print(f"FAIL: {finding['package']} {finding['id']} [{finding['severity']}] {finding['detail']} ({finding['source']})")
    if failing:
        print(f"{len(failing)} finding(s) need a fix or an exception in security-exceptions.json.")
        return 1
    print(f"audit gate: OK ({len(findings)} counted finding(s), {len(excepted)} excepted).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
