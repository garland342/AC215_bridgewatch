"""Versioned presentation contract. Raw snapshots remain the upgrade gate input."""

import copy
import hashlib
import json
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

PRIORITIES = ("emergency", "expedite", "investigate", "review")
SEVERITIES = ("critical", "high", "medium", "low", "unknown")
SOURCE_LABELS = {"cve": "CVE", "github": "GitHub Advisories", "kev": "CISA KEV", "osv": "OSV"}


def _date(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _safe_text(value) -> str:
    # Advisory titles and uploaded filenames must not inject terminal controls.
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(value)).strip()


def _links(evidence):
    urls = {url for entry in evidence for url in entry.get("references", []) if isinstance(url, str)}
    safe = []
    for url in urls:
        try:
            parsed = urlparse(url)
            if (parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username
                    and _safe_text(url) == url):
                safe.append(url)
        except ValueError:
            continue  # A malformed advisory link must not prevent report publication.
    return sorted(safe)


def _basis(dep, kinds):
    if dep.get("basis"):
        return dep["basis"]
    path = dep["lockfile"]
    fallback = "lockfile" if path.rsplit("/", 1)[-1] in ("uv.lock", "package-lock.json", "security-config") else "manifest"
    return "resolved" if kinds.get(path, fallback) == "lockfile" else "declared"


def coverage(inventory, details, kinds):
    """Count distinct package versions once, plus unresolved declarations by location."""
    sources = ("resolved", "declared", "sbom", "estimated")
    counts = dict.fromkeys(sources, 0)
    versions = {}
    estimated = set()
    for dep in inventory:
        key = dep["ecosystem"], dep["name"], dep["version"]
        basis = _basis(dep, kinds)
        if basis == "estimated":
            estimated.add((dep["ecosystem"], dep["name"], dep["lockfile"]))
        if key not in versions or sources.index(basis) < sources.index(versions[key]):
            versions[key] = basis
    for basis in versions.values():
        counts[basis] += 1
    unresolved = {(d["ecosystem"], d["name"], d["lockfile"]) for d in details.get("declarations", [])}
    counts["unresolved"] = len(unresolved - estimated)
    return counts


def repository_report(scan: dict) -> dict:
    """Group repeated advisory/package/version findings across lockfiles.

    Keep urgency and applicability separate. Fixed versions are reported
    candidates, not a recommendation to install any particular version.
    """
    details = scan.get("inventory_details", {})
    file_kinds = {f["path"]: f["kind"] for f in details.get("files", [])}
    groups = {}
    for finding in scan.get("findings", []):
        dep = finding["dependency"]
        key = (finding["advisory_id"], dep["ecosystem"], dep["name"], dep["version"])
        groups.setdefault(key, []).append(finding)
    findings = []
    for key, entries in groups.items():
        advisory_id, ecosystem, name, installed = key
        evidence = [e for finding in entries for e in finding.get("evidence", [])]
        priority = min((e["priority"] for e in entries), key=PRIORITIES.index)
        severity = min((e.get("severity", "unknown") for e in entries), key=SEVERITIES.index)
        affected = any(e.get("affected") is True for e in entries)
        locations = sorted({e["dependency"]["lockfile"] for e in entries})
        fixes = sorted({v for e in entries for v in e.get("fixed_versions", [])})
        basis = min((_basis(e["dependency"], file_kinds) for e in entries),
                    key=("resolved", "declared", "sbom", "estimated", "range").index)
        overlaps = {e.get("overlap") for e in evidence}
        applicability = "affected" if affected else "needs_review"
        if basis == "range":
            if "all" in overlaps:
                applicability = "affected_by_declaration"
            elif "some" in overlaps:
                applicability = "potential"
        elif basis in {"estimated", "sbom"}:
            applicability = "potential"
        if not affected:
            action, label = "confirm_applicability", "Confirm whether this version is affected"
        elif fixes:
            action, label = "validate_patch", "Test a reported fixed version"
        else:
            action, label = "investigate_mitigation", "Review vendor mitigation guidance"
        sources = {(e["source"], e["advisory_id"], e.get("modified")) for e in evidence}
        titles = sorted({_safe_text(e["title"]) for e in evidence if e.get("title")})
        findings.append({
            "id": hashlib.sha256(json.dumps([scan["repo_id"], *key]).encode()).hexdigest(),
            "advisory_id": advisory_id,
            "aliases": sorted({a for e in entries for a in e.get("aliases", [])}),
            "title": titles[0] if titles else f"{name}: {advisory_id}",
            "package": {"ecosystem": ecosystem, "name": name, "installed_version": installed,
                        "version_basis": basis},
            "severity": severity, "priority": priority,
            "applicability": applicability,
            "known_exploited": any(e.get("known_exploited") for e in entries),
            "locations": locations, "occurrence_count": len(locations),
            "reported_fixed_versions": fixes,
            "action": {"code": action, "label": label,
                       "bypass_wait": any(e.get("bypass_wait") for e in entries),
                       "validation_required": True, "automatic_update": False},
            "sources": [{"id": source, "label": SOURCE_LABELS.get(source, source),
                         "advisory_id": identifier, "updated_at": modified}
                        for source, identifier, modified in sorted(sources, key=lambda x: (x[0], x[1], x[2] or ""))],
            "references": _links(evidence),
        })
    findings.sort(key=lambda f: (PRIORITIES.index(f["priority"]), SEVERITIES.index(f["severity"]),
                                 f["package"]["name"], f["advisory_id"], f["package"]["installed_version"]))
    priority_counts = Counter(f["priority"] for f in findings)
    severity_counts = Counter(f["severity"] for f in findings)
    inventory = scan.get("inventory", [])
    return {
        "repo_id": scan["repo_id"], "checked_at": scan.get("checked_at"),
        "scan_complete": scan.get("complete") is True,
        "errors": scan.get("errors", []),
        "inventory": {"package_versions": len({(d["ecosystem"], d["name"], d["version"]) for d in inventory}),
                      "version_counts": coverage(inventory, details, file_kinds),
                      "commit": details.get("commit", ""),
                      "sboms": sum(f["kind"] == "sbom" for f in details.get("files", [])),
                      "lockfiles": sum(f["kind"] == "lockfile" for f in details["files"]) if details else len({d["lockfile"] for d in inventory}),
                      "manifests": sum(f["kind"] in {"constraint", "manifest"} for f in details.get("files", [])),
                      "files": details.get("files", []), "issues": details.get("issues", []),
                      "coverage": "partial" if details.get("issues") or any(e.get("source") == "inventory" for e in scan.get("errors", [])) else "resolved"},
        "summary": {"findings": len(findings),
                    "finding_occurrences": sum(f["occurrence_count"] for f in findings),
                    "by_priority": {p: priority_counts[p] for p in PRIORITIES},
                    "by_severity": {s: severity_counts[s] for s in SEVERITIES},
                    "potential": sum(f["applicability"] in {"potential", "affected_by_declaration"} for f in findings),
                    "known_exploited": sum(f["known_exploited"] for f in findings)},
        "findings": findings,
    }


def report_snapshot(scans: list[dict], run: dict) -> dict:
    """Produce the persisted report without worker events or raw evidence blobs."""
    return {
        "schema_version": 1,
        "checked_at": run.get("checked_at"),
        "scan_complete": run.get("complete") is True,
        "active_repo_ids": run.get("repo_ids", []),
        "errors": run.get("errors", []),
        "feeds": [{"id": source, "label": SOURCE_LABELS.get(source, source),
                   "status": "error" if state.get("error") else "ok" if state.get("last_success") else "pending",
                   "last_success_at": state.get("last_success"), "error": state.get("error")}
                  for source, state in sorted(run.get("feeds", {}).items()) if state],
        "repositories": [repository_report(s) for s in sorted(scans, key=lambda s: s["repo_id"])],
    }


def present_report(snapshot: dict, *, now: str, max_age: int = 900, repo_id: str | None = None) -> dict:
    """Apply freshness at read time, never label an old successful scan healthy."""
    report = copy.deepcopy(snapshot)
    current = _date(now)
    if current is None:
        raise ValueError("now must be a valid timestamp")
    checked = _date(report.get("checked_at"))
    age = (current - checked).total_seconds() if checked else None
    fresh = age is not None and 0 <= age <= max_age
    report["generated_at"] = now
    report["status"] = "not_scanned" if checked is None else "stale" if not fresh else "complete" if report["scan_complete"] else "incomplete"
    report["freshness"] = {"age_seconds": round(age) if age is not None else None,
                           "max_age_seconds": max_age,
                           "expires_at": (checked + timedelta(seconds=max_age)).isoformat() if checked else None}
    if repo_id is not None:
        report["repositories"] = [r for r in report["repositories"] if r["repo_id"] == repo_id]
    shared_failure = bool(report["errors"]) or any(f["status"] == "error" for f in report["feeds"])
    active = set(report.pop("active_repo_ids", []))
    for repo in report["repositories"]:
        date = _date(repo.get("checked_at"))
        age = (current - date).total_seconds() if date else None
        repo["status"] = (
            "inactive" if repo["repo_id"] not in active else
            "not_scanned" if date is None else
            "stale" if age is None or not 0 <= age <= max_age or not fresh else
            "incomplete" if not repo["scan_complete"] or shared_failure else "complete"
        )
    return report


def render_text(report: dict) -> str:
    lines = [f"Security monitoring | {report['status'].replace('_', ' ').upper()}",
             f"Last scan: {report.get('checked_at') or 'Not scanned yet'}"]
    if report.get("feeds"):
        lines.append("Sources: " + " | ".join(f"{f['label']}: {f['status']}" for f in report["feeds"]))
    for error in report.get("errors", []):
        lines.append(f"Error: {error.get('source', 'worker')}: {error.get('error', error)}" if isinstance(error, dict) else f"Error: {error}")
    for repo in report["repositories"]:
        summary = repo["summary"]
        counts = summary["by_priority"]
        lines.extend(["", f"Repository: {repo['repo_id']} | {repo['status'].upper()}",
                      f"Findings: {summary['findings']} unique | Dependency locations: {summary['finding_occurrences']}",
                      " | ".join(f"{p.title()}: {counts[p]}" for p in PRIORITIES)])
        for error in repo["errors"]:
            if error.get("source") == "inventory" and repo.get("inventory", {}).get("issues"):
                continue
            lines.append(f"Coverage: {error}")
        for issue in repo.get("inventory", {}).get("issues", []):
            if issue.get("package"):
                lines.append(f"  Unresolved: {issue['package']} {issue.get('requirement', '')} in {issue['file']}: {issue['reason']}")
            else:
                lines.append(f"Coverage: {issue['file']}: {issue['reason']}")
        if not repo["findings"]:
            lines.append("No findings recorded." if repo["status"] == "complete" else "Findings unavailable or coverage incomplete.")
        for finding in repo["findings"]:
            package = finding["package"]
            lines.extend(["", f"[{finding['priority'].upper()}] {package['name']} {package['installed_version']} ({package['ecosystem']})",
                          f"  {finding['advisory_id']} | Severity: {finding['severity']} | Applicability: {finding['applicability']}",
                          "  Locations: " + ", ".join(finding["locations"]),
                          "  Reported fixes: " + (", ".join(finding["reported_fixed_versions"]) or "None reported; review mitigations"),
                          "  Next: " + finding["action"]["label"]])
            if finding["known_exploited"]:
                lines.append("  Known exploitation: listed in CISA KEV")
            if package.get("version_basis") == "declared":
                lines.append("  Version evidence: declared manifest pin; installed version and transitive coverage are unverified")
            elif package.get("version_basis") in ("estimated", "sbom", "range"):
                lines.append(f"  Version evidence: {package['version_basis']}, installation unverified")
    if any(repo["findings"] for repo in report["repositories"]):
        lines.extend(["", "Reported fixes require validation. No packages were changed."])
    return "\n".join(_safe_text(line) if line and not line.startswith("  ") else "  " + _safe_text(line) if line else "" for line in lines)
