"""Collect security evidence, match it to inventories, and emit policy events."""

import json
import re
from dataclasses import asdict
from pathlib import Path
from urllib.parse import urlparse

from packaging.specifiers import SpecifierSet
from semantic_version import NpmSpec

from bridgewatch_monitor.security.feeds import Feeds, affected_identities
from bridgewatch_monitor.security.inventory import Dependency, SecurityError, canonical_name, read_inventory
from bridgewatch_monitor.security.policy import cve_affected, decision, severity, version
from bridgewatch_monitor.security.store import SecurityStore, digest


def load_config(path: Path | None) -> dict:
    config = json.loads(path.read_text()) if path else {}
    if not isinstance(config, dict) or set(config) - {"products", "integrations", "vendor_feeds"}:
        raise SecurityError("security config supports products, integrations and vendor_feeds only")
    for key in ("products", "integrations", "vendor_feeds"):
        if not isinstance(config.get(key, []), list):
            raise SecurityError(f"{key} must be a list")
    for mapping in config.get("products", []):
        if not isinstance(mapping, dict) or not all(isinstance(mapping.get(k), str) and mapping[k] for k in ("ecosystem", "name", "vendor", "product")):
            raise SecurityError("product mapping requires ecosystem, name, vendor, product")
        if mapping["ecosystem"] not in ("PyPI", "npm"):
            raise SecurityError("product mapping ecosystem must be PyPI or npm")
    for integration in config.get("integrations", []):
        if not isinstance(integration, dict) or not all(isinstance(integration.get(k), str) and integration[k] for k in ("repo_id", "name", "version", "vendor", "product")):
            raise SecurityError("integration requires repo_id, name, version, vendor, product")
    for url in config.get("vendor_feeds", []):
        if not isinstance(url, str):
            raise SecurityError("vendor feed URLs must be strings")
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise SecurityError("vendor feeds require HTTPS URLs without credentials")
    return config


def identities(dependency: Dependency, config: dict) -> list[str]:
    result = [dependency.identity]
    mappings = config.get("integrations", []) if dependency.ecosystem == "API" else config.get("products", [])
    for item in mappings:
        if dependency.ecosystem == "API":
            matches = item["repo_id"] == dependency.repo_id and item["name"] == dependency.name
        else:
            matches = item["ecosystem"] == dependency.ecosystem and canonical_name(dependency.ecosystem, item["name"]) == dependency.name
        if matches:
            result.append("vendor:" + item["vendor"].casefold() + ":" + item["product"].casefold())
    return result


def observation(source: str, dep: Dependency, record: dict, *, advisory_id: str, aliases: list,
                affected: bool | None = True, fixed: list | None = None, urgent: bool = False,
                references: list | None = None, modified: str | None = None) -> dict:
    return {"source": source, "dependency": asdict(dep), "advisory_id": advisory_id,
            "title": record.get("summary") or record.get("title") or record.get("containers", {}).get("cna", {}).get("title"),
            "aliases": sorted(set([advisory_id, *aliases])), "affected": affected,
            "severity": severity(record), "fixed_versions": sorted(set(fixed or [])),
            "urgent": urgent, "references": sorted(set(references or [])),
            "modified": modified, "revision": digest(record)}


def osv_observations(data: dict, dep: Dependency) -> list[dict]:
    result = []
    for record in data.get(dep.query_key, []):
        fixed = []
        for affected in record.get("affected", []):
            package = affected.get("package", {})
            if package.get("ecosystem") != dep.ecosystem or canonical_name(dep.ecosystem, package.get("name", "")) != dep.name:
                continue
            fixed.extend(event["fixed"] for r in affected.get("ranges", []) if r.get("type") != "GIT" for event in r.get("events", []) if "fixed" in event)
        result.append(observation("osv", dep, record, advisory_id=record["id"], aliases=record.get("aliases", []),
                                  fixed=fixed, modified=record.get("modified"),
                                  references=[r["url"] for r in record.get("references", []) if "url" in r]))
    return result


def range_match(dep: Dependency, expression: str) -> bool | None:
    try:
        if dep.ecosystem == "PyPI":
            return SpecifierSet(expression).contains(version(dep.ecosystem, dep.version), prereleases=True)
        if dep.ecosystem == "npm":
            normalized = re.sub(r"(<=|>=|<|>|=)\s+", r"\1", expression.replace(",", " "))
            return NpmSpec(" ".join(normalized.split())).match(version(dep.ecosystem, dep.version))
    except ValueError:
        pass
    return None


def github_observations(data: list, dep: Dependency) -> list[dict]:
    result = []
    for record in data:
        if record.get("withdrawn_at"):
            continue
        matches, fixed = [], []
        for affected in record.get("vulnerabilities", []):
            package = affected["package"]
            ecosystem = {"pip": "PyPI", "npm": "npm"}.get(package.get("ecosystem"))
            if ecosystem != dep.ecosystem or canonical_name(dep.ecosystem, package["name"]) != dep.name:
                continue
            matches.append(range_match(dep, affected.get("vulnerable_version_range", "")) if affected.get("vulnerable_version_range") else None)
            if affected.get("first_patched_version"):
                fixed.append(affected["first_patched_version"])
        if not matches or all(x is False for x in matches):
            continue
        result.append(observation("github", dep, record, advisory_id=record["ghsa_id"],
                                  aliases=[i["value"] for i in record.get("identifiers", [])],
                                  affected=True if True in matches else None, fixed=fixed,
                                  urgent=record.get("type") == "malware", modified=record.get("updated_at"),
                                  references=record.get("references", [])))
    return result


def cve_observations(store: SecurityStore, dep: Dependency, config: dict) -> list[dict]:
    keys = identities(dep, config)
    result = []
    for record in store.matching_cves(keys):
        metadata = record["cveMetadata"]
        if metadata.get("state") != "PUBLISHED":
            continue
        matches, references = [], []
        containers = [record.get("containers", {}).get("cna", {}), *record.get("containers", {}).get("adp", [])]
        for container in containers:
            references.extend(r["url"] for r in container.get("references", []) if "url" in r)
            for affected in container.get("affected", []):
                if set(keys) & set(affected_identities(affected)):
                    matches.append(cve_affected(dep, affected))
        if matches and not all(x is False for x in matches):
            result.append(observation("cve", dep, record, advisory_id=metadata["cveId"], aliases=[],
                                      affected=True if True in matches else None, references=references,
                                      modified=metadata.get("dateUpdated")))
    return result


def vendor_observations(source: str, data: dict, dep: Dependency) -> list[dict]:
    """Explicit, operator-configured vendor JSON adapter; no prose heuristics."""
    if not isinstance(data.get("advisories"), list):
        raise SecurityError("vendor feed requires an advisories array")
    result = []
    for record in data["advisories"]:
        if record.get("withdrawn") or record["ecosystem"] != dep.ecosystem or canonical_name(dep.ecosystem, record["package"]) != dep.name:
            continue
        if "affected_versions" in record:
            affected = dep.version in record["affected_versions"]
        else:
            affected = range_match(dep, record["affected_range"]) if record.get("affected_range") else None
        if affected is False:
            continue
        result.append(observation(source, dep, record, advisory_id=record["id"], aliases=record.get("aliases", []),
                                  affected=affected, urgent=record.get("urgent") is True,
                                  fixed=record.get("fixed_versions", []), modified=record["modified"],
                                  references=record.get("references", [])))
    return result


def merge_findings(observations: list[dict], kev: dict) -> list[dict]:
    """Join aliases per dependency, retaining evidence and uncertainty."""
    groups = []
    for item in observations:
        overlaps = [g for g in groups if g[0]["dependency"] == item["dependency"] and
                    set(item["aliases"]) & {a for r in g for a in r["aliases"]}]
        combined = [item]
        for group in overlaps:
            combined.extend(group)
            groups.remove(group)
        groups.append(combined)
    findings = []
    ranks = {"unknown": 0, "low": 1, "medium": 2, "high": 3, "critical": 4}
    for group in groups:
        aliases = sorted({a for r in group for a in r["aliases"]})
        primary = next((a for a in aliases if a.startswith("CVE-")), aliases[0])
        dep = group[0]["dependency"]
        level = max((r["severity"] for r in group), key=ranks.get)
        # Unknown severity must remain visible when all known evidence is low.
        if any(r["severity"] == "unknown" for r in group) and ranks[level] < 3:
            level = "unknown"
        affected = True if any(r["affected"] is True for r in group) else None
        exploited = any(a in kev for a in aliases)
        priority = decision(affected=affected, severity=level, exploited=exploited, urgent=any(r["urgent"] for r in group))
        fixes = sorted({v for r in group for v in r["fixed_versions"]})
        findings.append({"key": digest([dep, primary]), "advisory_id": primary, "aliases": aliases,
                         "dependency": dep, "affected": affected, "severity": level,
                         "known_exploited": exploited, "priority": priority,
                         "interrupt_scheduler": priority == "emergency" or (priority == "investigate" and (exploited or level == "critical")),
                         "bypass_wait": priority == "emergency", "validation_required": True,
                         "fixed_versions": fixes, "fix_status": "candidates_require_validation" if fixes else "no_confirmed_fix",
                         "action": "validate_patch" if fixes else "investigate_mitigation",
                         "kev_evidence": [kev[a] for a in aliases if a in kev],
                         "evidence": sorted(group, key=lambda r: (r["source"], r["advisory_id"]))})
    return sorted(findings, key=lambda f: f["key"])


def run_security_check(repos: dict[str, Path], config: dict, store: SecurityStore, feeds: Feeds, now: str) -> dict:
    inventories, inventory_errors = {}, {}
    inventory_details = {}
    for repo_id, root in repos.items():
        try:
            result = read_inventory(root, repo_id)
            inventories[repo_id] = result.dependencies
            inventory_details[repo_id] = {"files": result.files, "issues": result.issues}
            if result.issues:
                first = result.issues[0]
                inventory_errors[repo_id] = (f"{len(result.issues)} inventory issue(s); "
                                             f"{first['file']}: {first['reason']}. See inventory.issues for details")
        except (OSError, SecurityError) as error:
            inventories[repo_id] = []
            inventory_errors[repo_id] = str(error)
    for item in config.get("integrations", []):
        if item["repo_id"] in repos:
            inventories[item["repo_id"]].append(Dependency(item["repo_id"], "API", item["name"], item["version"], "security-config"))
    dependencies = sorted({d for rows in inventories.values() for d in rows})
    errors, data = {}, {}
    operations = {"osv": lambda: feeds.osv(dependencies), "github": lambda: feeds.github(dependencies),
                  "kev": feeds.kev}
    for index, url in enumerate(config.get("vendor_feeds", [])):
        operations[f"vendor:{index}"] = lambda url=url: feeds.json(url, conditional=True)
    operations["cve"] = feeds.sync_cves
    initial_events = []
    for source, operation in operations.items():
        if source == "cve" and not store.get("cve_checkpoint"):
            # A full CVE download must not hide already-known package emergencies.
            partial = _save_scans(inventories, inventory_errors, config, store, now, operations,
                                  data, {**errors, "cve": "initial CVE bootstrap in progress"}, inventory_details)
            initial_events = partial["events"]
        try:
            data[source] = operation()
            store.put("feed:" + source, {"last_success": now, "last_attempt": now, "error": None})
        except Exception as error:
            # Isolate source outages and parsing failures. No failed source can
            # clear its previous findings or permit an upgrade.
            errors[source] = f"{type(error).__name__}: {error}"
            previous = store.get("feed:" + source, {})
            store.put("feed:" + source, {**previous, "last_attempt": now, "error": errors[source]})
    result = _save_scans(inventories, inventory_errors, config, store, now, operations, data, errors, inventory_details)
    result["events"] = initial_events + result["events"]
    store.put("last_run", result)
    return result


def _save_scans(inventories, inventory_errors, config, store, now, operations, data, errors, inventory_details):
    if "kev" in data:
        store.put("kev", data["kev"])
    kev = data.get("kev", store.get("kev", {}))
    scans, events = [], []
    for repo_id, deps in inventories.items():
        previous = store.get("scan:" + repo_id, {})
        observations = previous.get("observations", {}).copy()
        repo_errors = dict(errors)
        if repo_id in inventory_errors:
            repo_errors["inventory"] = inventory_errors[repo_id]
        for source in operations:
            if source == "kev" or source in errors:
                continue
            try:
                current = []
                for dep in deps:
                    if source == "osv":
                        current.extend(osv_observations(data[source], dep))
                    elif source == "github":
                        current.extend(github_observations(data[source], dep))
                    elif source == "cve":
                        current.extend(cve_observations(store, dep, config))
                    else:
                        current.extend(vendor_observations(source, data[source], dep))
                if repo_id in inventory_errors:
                    # Partial inventories may add findings, but cannot withdraw
                    # evidence for dependencies we can no longer inspect.
                    checked = {digest(asdict(dep)) for dep in deps}
                    current.extend(row for row in observations.get(source, [])
                                   if digest(row["dependency"]) not in checked)
                observations[source] = current
            except Exception as error:
                repo_errors[source] = f"matching failed: {type(error).__name__}: {error}"
        # Removed configuration cannot silently withdraw old vendor findings.
        for source in observations.keys() - operations.keys():
            repo_errors[source] = "source removed from configuration; findings require review"
        findings = merge_findings([r for rows in observations.values() for r in rows], kev)
        inventory_data = [asdict(d) for d in sorted(deps)]
        scan = {"repo_id": repo_id, "checked_at": now, "complete": not repo_errors,
                "inventory": inventory_data, "inventory_digest": digest(inventory_data),
                "inventory_details": inventory_details.get(repo_id, {"files": [], "issues": []}),
                "observations": observations, "findings": findings,
                "errors": [{"source": k, "error": v} for k, v in sorted(repo_errors.items())]}
        events.extend(asdict(e) for e in store.save_scan(scan))
        scans.append(scan)
    result = {"checked_at": now, "complete": not errors and not inventory_errors and all(s["complete"] for s in scans),
              "repositories": len(scans), "repo_ids": sorted(inventories), "events": events,
              "feeds": {source: store.get("feed:" + source) for source in operations},
              "cve_checkpoint": store.get("cve_checkpoint"), "kev_provider": store.get("kev_provider"),
              "errors": [{"source": k, "error": v} for k, v in sorted(errors.items())],
              "emergencies": sum(f["priority"] == "emergency" for s in scans for f in s["findings"])}
    store.put("last_run", result)
    return result
