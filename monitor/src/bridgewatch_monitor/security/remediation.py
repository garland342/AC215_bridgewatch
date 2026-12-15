"""Plan security drafts from a fresh hosted scan. No GitHub writes or model calls."""

import json
import logging
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath

from bridgewatch_monitor.registry import load_sources
from bridgewatch_monitor.security.check import cve_observations, github_observations, vendor_observations
from bridgewatch_monitor.security.inventory import Dependency
from bridgewatch_monitor.security.policy import timestamp, version
from bridgewatch_monitor.security.store import digest

logger = logging.getLogger(__name__)
QUEUE = "outbox/security/queue.json"
STABLE = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}")
ADVISORY = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{1,127}")


def registry():
    return {
        (p.ecosystem, p.name): source.integration for source in load_sources() if source.notify for p in source.packages
    }


def declared_paths(repo, ecosystem, name, old, locations):
    """Require a direct pin for every occurrence. Never edit a transitive lock entry."""
    paths = set()
    for location in locations:
        path = PurePosixPath(location)
        if path.name == "uv.lock":
            path = path.with_name("pyproject.toml")
        elif path.name == "package-lock.json":
            path = path.with_name("package.json")
        if ecosystem == "PyPI" and path.match("requirements*.txt"):
            paths.add(str(path))
        elif any(
            (d["ecosystem"], d["name"], d["version"], d["lockfile"]) == (ecosystem, name, old, str(path))
            for d in repo.direct
        ):
            paths.add(str(path))
        else:
            return []
    return sorted(paths)


def candidate_versions(ecosystem, old, findings):
    """Consider stable upgrades only, in ecosystem version order."""
    if not STABLE.fullmatch(old):
        return []
    installed = version(ecosystem, old)
    choices = set()
    minimum = installed
    for finding in findings:
        fixes = []
        for value in finding["reported_fixed_versions"]:
            if not STABLE.fullmatch(value):
                continue
            try:
                parsed = version(ecosystem, value)
            except ValueError:
                continue
            if parsed > installed:
                choices.add((parsed, value))
                fixes.append(parsed)
        if not fixes:
            return []
        minimum = max(minimum, min(fixes))
    return [value for parsed, value in sorted(choices) if parsed >= minimum][:8]


def select_target(client, store, evidence, config, repo, ecosystem, name, old, findings):
    candidates = []
    for value in candidate_versions(ecosystem, old, findings):
        dep = Dependency(repo, ecosystem, name, value, "")
        if github_observations(evidence["github"].get((ecosystem, name), []), dep):
            continue
        if cve_observations(store, dep, config):
            continue
        if any(vendor_observations(key, feed, dep) for key, feed in evidence.items() if key.startswith("vendor:")):
            continue
        candidates.append(value)
    if not candidates:
        return None
    # A separate batch avoids evicting the scanner's OSV detail cache. A
    # paginated or malformed reply cannot establish that a target is clean.
    queries = [{"package": {"ecosystem": ecosystem, "name": name}, "version": v} for v in candidates]
    results = client.json("https://api.osv.dev/v1/querybatch", body={"queries": queries})["results"]
    if not isinstance(results, list) or len(results) != len(queries):
        return None
    return next(
        (v for v, answer in zip(candidates, results, strict=True) if answer == {} or answer == {"vulns": []}), None
    )


def plans(report, repos, client, store, evidence, config):
    allowed = registry()
    # Share identical candidate checks across repositories in this scan.
    checked_targets = {}
    for row in report["repositories"]:
        name = row["repo_id"]
        inventory = repos[name]
        groups = defaultdict(list)
        for finding in row["findings"]:
            finding["remediation"] = {"status": "monitoring"}
            pkg = finding["package"]
            eco, package, old = pkg["ecosystem"], pkg["name"], pkg["installed_version"]
            integration = allowed.get((eco.lower(), package))
            if not integration or integration not in inventory.integrations:
                continue
            if (
                pkg["version_basis"] not in ("declared", "resolved")
                or finding["applicability"] != "affected"
                or not any(dep.query_key == (eco, package, old) and not dep.basis for dep in inventory.dependencies)
            ):
                continue
            if not finding["known_exploited"] and finding["severity"] not in ("high", "critical"):
                if finding["severity"] == "medium":
                    finding["remediation"]["status"] = "review"
                continue
            if not finding["reported_fixed_versions"]:
                continue
            groups[eco, package, old, integration].append(finding)

        for (eco, package, old, integration), findings in groups.items():
            locations = {path for f in findings for path in f["locations"]}
            paths = declared_paths(inventory, eco, package, old, locations)
            if not paths:
                continue
            for finding in findings:
                finding["remediation"]["status"] = "review"
            if (
                not inventory.commit
                or not evidence
                or report["errors"]
                or any(e["source"] != "inventory" for e in row["errors"])
            ):
                continue
            ids = sorted({f["advisory_id"] for f in findings})
            if not all(ADVISORY.fullmatch(i) for i in ids):
                continue
            try:
                signature = (eco, package, old, tuple(candidate_versions(eco, old, findings)))
                if signature not in checked_targets:
                    checked_targets[signature] = select_target(
                        client, store, evidence, config, name, eco, package, old, findings
                    )
                target = checked_targets[signature]
            except Exception as error:
                logger.warning("Security candidate check failed (%s)", type(error).__name__)
                continue
            if not target:
                continue
            job = {
                "repository": name,
                "integration": integration,
                "ecosystem": eco,
                "package": package,
                "old": old,
                "target": target,
                "paths": paths,
                "advisories": ids,
            }
            # A code-only push refreshes HEAD without buying another analysis.
            job["id"] = digest(job)
            job["commit"] = inventory.commit
            yield job, findings


def sync(bucket, report, repos, client, store, evidence, config):
    jobs = []
    checked = report["checked_at"]
    active = set()
    fresh = 0 <= (datetime.now(UTC) - timestamp(checked)).total_seconds() <= 900
    if not fresh:
        evidence = {}
    for job, findings in plans(report, repos, client, store, evidence, config):
        key = job["id"]
        active.add(key)
        repo = job["repository"]
        state = {"status": "queued", "target": job["target"]}
        blob = bucket.get_blob(f"outbox/security/results/{key}.json", timeout=10)
        if blob:
            result = json.loads(blob.download_as_bytes(timeout=10))
            status = result.get("status")
            state["status"] = status if status in ("analyzing", "pr") else "review"
            if status == "analyzing" and blob.updated and datetime.now(UTC) - blob.updated > timedelta(minutes=15):
                state["status"] = "review"
            if status == "pr" and re.fullmatch(
                r"https://github.com/" + re.escape(repo) + r"/pull/[1-9][0-9]*", result.get("url", ""), re.I
            ):
                state["url"] = result["url"]
                store.put("draft:" + key, {**job, "url": result["url"]})
            elif status == "pr":
                state["status"] = "review"
        if state["status"] in ("queued", "analyzing"):
            jobs.append(job)
        for finding in findings:
            finding["remediation"] = state

    # Keep a short history after the advisory disappears. Require positive
    # evidence of the new version, never infer resolution from a failed scan.
    history = store.get("draft-history", [])
    keys = list(dict.fromkeys([*sorted(active), *history]))[:200]
    store.put("draft-history", keys)
    rows = {row["repo_id"]: row for row in report["repositories"]}
    for key in keys:
        job = store.get("draft:" + key)
        if not job or key in active or job["repository"] not in rows or not evidence:
            continue
        row = rows[job["repository"]]
        inv = repos[job["repository"]]
        versions = {
            d.version
            for d in inv.dependencies
            if d.ecosystem == job["ecosystem"] and d.name == job["package"] and not d.basis
        }
        if (
            versions == {job["target"]}
            and inv.commit != job["commit"]
            and not any(f["package"]["name"] == job["package"] for f in row["findings"])
            and not any(e["source"] != "inventory" for e in row["errors"])
        ):
            row.setdefault("resolved_remediations", []).append(
                {k: job[k] for k in ("package", "target", "url", "advisories")}
            )

    # The only writer replaces the entire pending set, including cancellations.
    if jobs or store.get("security-queue-active", True):
        if jobs:
            store.put("security-queue-active", True)
        bucket.blob(QUEUE).upload_from_string(
            json.dumps({"checked_at": checked, "jobs": jobs}), content_type="application/json", timeout=15
        )
        if not jobs:
            store.put("security-queue-active", False)
