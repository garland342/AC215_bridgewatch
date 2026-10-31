"""Security policy regressions: fresh emergencies, uncertainty and failed feeds."""

import copy
import json
from dataclasses import asdict
from pathlib import Path

import pytest

from bridgewatch_monitor.security.check import (
    cve_observations, github_observations, load_config, merge_findings,
    observation, range_match, run_security_check, vendor_observations,
)
from bridgewatch_monitor.security.feeds import cve_identities
from bridgewatch_monitor.security.inventory import Dependency, SecurityError, inventory
from bridgewatch_monitor.security.policy import cve_affected, decision, severity, upgrade_gate
from bridgewatch_monitor.security.store import SecurityStore, digest

NOW = "2026-10-31T15:00:00Z"
DEP = Dependency("example", "PyPI", "demo-pkg", "1.2.0", "uv.lock")


def write_uv(root, version="1.2.0"):
    root.mkdir(parents=True, exist_ok=True)
    (root / "uv.lock").write_text(f'''version = 1
[[package]]
name = "Demo_Pkg"
version = "{version}"
source = {{registry = "https://pypi.org/simple"}}
[[package]]
name = "local-project"
version = "0.1.0"
source = {{editable = "."}}
''')
    return root


def advisory(level="critical"):
    return {"id": "GHSA-demo", "aliases": ["CVE-2026-12345"], "modified": NOW,
            "database_specific": {"severity": level}, "affected": [
                {"package": {"ecosystem": "PyPI", "name": "demo-pkg"},
                 "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "0"}, {"fixed": "1.2.1"}]}]}]}


@pytest.fixture
def store(tmp_path):
    instance = SecurityStore(tmp_path / "data")
    instance.put("cve_checkpoint", NOW)
    yield instance
    instance.close()


class FakeFeeds:
    def __init__(self):
        self.record = advisory()
        self.kevs = {}
        self.failure = None

    def osv(self, deps):
        if self.failure:
            raise SecurityError(self.failure)
        return {d.query_key: [copy.deepcopy(self.record)] if self.record else [] for d in deps}

    def github(self, deps):
        return []

    def kev(self):
        return self.kevs

    def sync_cves(self):
        pass


def test_inventory_includes_nested_transitive_and_scoped_dependencies(tmp_path):
    write_uv(tmp_path / "python")
    npm = tmp_path / "js"
    npm.mkdir()
    (npm / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3, "packages": {
        "": {"name": "local-project"},
        "node_modules/@scope/pkg": {"version": "2.0.1", "dev": True},
        "node_modules/x/node_modules/y": {"version": "3.0.0", "optional": True},
        "node_modules/alias": {"name": "real-name", "version": "1.0.0"},
        "node_modules/local": {"link": True, "resolved": "packages/local"},
    }}))
    rows = inventory(tmp_path, "repo")
    assert {(r.ecosystem, r.name, r.version) for r in rows} == {
        ("PyPI", "demo-pkg", "1.2.0"), ("npm", "@scope/pkg", "2.0.1"),
        ("npm", "y", "3.0.0"), ("npm", "real-name", "1.0.0"),
    }


def test_inventory_never_follows_symlink(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = write_uv(tmp_path / "outside")
    (root / "uv.lock").symlink_to(outside / "uv.lock")
    with pytest.raises(SecurityError, match="symlink|unsafe"):
        inventory(root, "repo")


@pytest.mark.parametrize("manifest", ["requirements.txt", "poetry.lock", "package.json", "pyproject.toml"])
def test_missing_supported_lockfile_is_a_coverage_failure(tmp_path, manifest):
    (tmp_path / manifest).write_text("{}")
    with pytest.raises(SecurityError):
        inventory(tmp_path, "repo")


def test_private_package_is_not_matched_as_public_package(tmp_path):
    write_uv(tmp_path)
    path = tmp_path / "uv.lock"
    path.write_text(path.read_text().replace("https://pypi.org/simple", "https://private.example/simple"))
    with pytest.raises(SecurityError, match="non-PyPI"):
        inventory(tmp_path, "repo")


@pytest.mark.parametrize("ecosystem,current,expression,expected", [
    ("PyPI", "1.10.0", ">=1.2,<2", True),
    ("PyPI", "2.0rc1", ">=1,<2", False),
    ("PyPI", "1.2.1", "<1.2.1", False),
    ("npm", "1.10.0", ">=1.2.0, <2.0.0", True),
    ("npm", "2.0.0", ">=1.2.0, <2.0.0", False),
    ("npm", "1.2.3", "garbage", None),
])
def test_ecosystem_version_matching(ecosystem, current, expression, expected):
    assert range_match(Dependency("r", ecosystem, "p", current, "lock"), expression) is expected


def test_cve_ranges_and_unknown_schemes():
    affected = {"defaultStatus": "unaffected", "versions": [
        {"version": "1.0.0", "lessThan": "1.2.1", "versionType": "python", "status": "affected"}]}
    assert cve_affected(DEP, affected) is True
    assert cve_affected(Dependency("r", "PyPI", "demo-pkg", "1.2.1", "lock"), affected) is False
    affected["versions"][0]["versionType"] = "custom"
    assert cve_affected(DEP, affected) is None
    affected["versions"][0]["changes"] = [{"at": "1.1", "status": "unaffected"}]
    assert cve_affected(DEP, affected) is None


@pytest.mark.parametrize("affected,level,exploited,urgent,expected", [
    (True, "low", True, False, "emergency"),
    (True, "critical", False, False, "emergency"),
    (True, "unknown", False, False, "expedite"),
    (True, "low", False, True, "emergency"),
    (None, "critical", True, False, "investigate"),
    (False, "critical", True, True, "unaffected"),
])
def test_emergency_policy(affected, level, exploited, urgent, expected):
    assert decision(affected=affected, severity=level, exploited=exploited, urgent=urgent) == expected


def test_cvss_vectors_and_malformed_vectors():
    assert severity({"severity": [{"score": "CVSS:3.1/AV:N/AC:L/PR:N/UI:N/S:U/C:H/I:H/A:H"}]}) == "critical"
    assert severity({"severity": [{"score": "malformed"}]}) == "unknown"


def test_first_scan_emits_existing_vulnerability_and_repeat_is_idempotent(tmp_path, store):
    root = write_uv(tmp_path / "repo")
    feeds = FakeFeeds()
    first = run_security_check({"example": root}, {}, store, feeds, NOW)
    assert first["complete"] and first["emergencies"] == 1
    finding = store.get("scan:example")["findings"][0]
    assert finding["bypass_wait"] and finding["validation_required"]
    assert finding["fixed_versions"] == ["1.2.1"]
    assert len(store.events()) == 1
    second = run_security_check({"example": root}, {}, store, feeds, NOW)
    assert second["events"] == []
    assert second["emergencies"] == 1


def test_package_emergencies_are_durable_before_initial_cve_download(tmp_path, store):
    root = write_uv(tmp_path / "repo")
    store.put("cve_checkpoint", None)
    feeds = FakeFeeds()
    def bootstrap():
        partial = store.get("scan:example")
        assert not partial["complete"]
        assert partial["findings"][0]["priority"] == "emergency"
        assert any(e["kind"] == "finding_updated" for e in store.events())
        store.put("cve_checkpoint", NOW)
    feeds.sync_cves = bootstrap
    result = run_security_check({"example": root}, {}, store, feeds, NOW)
    assert result["complete"]
    assert store.events()[-1]["kind"] == "coverage_restored"


def test_modified_advisory_revises_event_even_without_new_id(tmp_path, store):
    root = write_uv(tmp_path / "repo")
    feeds = FakeFeeds()
    run_security_check({"example": root}, {}, store, feeds, NOW)
    feeds.record["modified"] = "2026-10-31T15:05:00Z"
    feeds.record["affected"][0]["ranges"][0]["events"][-1]["fixed"] = "1.2.2"
    run_security_check({"example": root}, {}, store, feeds, NOW)
    assert len(store.events()) == 2
    assert store.get("scan:example")["findings"][0]["fixed_versions"] == ["1.2.2"]


def test_kev_escalates_existing_advisory_and_emits_revision(tmp_path, store):
    root = write_uv(tmp_path / "repo")
    feeds = FakeFeeds()
    feeds.record = advisory("low")
    run_security_check({"example": root}, {}, store, feeds, NOW)
    feeds.kevs = {"CVE-2026-12345": {"cveID": "CVE-2026-12345", "requiredAction": "Apply mitigation"}}
    result = run_security_check({"example": root}, {}, store, feeds, NOW)
    assert result["emergencies"] == 1
    assert len(store.events()) == 2
    assert store.events(after=1)[0]["payload"]["finding"]["known_exploited"]


def test_source_failure_preserves_findings_then_withdrawal_emits_event(tmp_path, store):
    root = write_uv(tmp_path / "repo")
    feeds = FakeFeeds()
    run_security_check({"example": root}, {}, store, feeds, NOW)
    feeds.failure = "rate limited"
    result = run_security_check({"example": root}, {}, store, feeds, NOW)
    assert not result["complete"] and result["emergencies"] == 1
    assert store.events()[-1]["kind"] == "coverage_degraded"
    feeds.failure = None
    feeds.record = None
    run_security_check({"example": root}, {}, store, feeds, NOW)
    assert store.get("scan:example")["findings"] == []
    assert any(e["kind"] == "finding_no_longer_reported" for e in store.events())


def test_inventory_failure_never_clears_old_findings(tmp_path, store):
    root = write_uv(tmp_path / "repo")
    run_security_check({"example": root}, {}, store, FakeFeeds(), NOW)
    (root / "uv.lock").write_text("broken")
    result = run_security_check({"example": root}, {}, store, FakeFeeds(), NOW)
    assert not result["complete"] and result["emergencies"] == 1
    assert store.get("scan:example")["errors"][0]["source"] == "inventory"


def test_aliases_deduplicate_across_feeds_and_preserve_evidence():
    record = advisory()
    first = observation("osv", DEP, record, advisory_id="GHSA-demo", aliases=["CVE-2026-12345"])
    second = observation("cve", DEP, record, advisory_id="CVE-2026-12345", aliases=[])
    findings = merge_findings([first, second], {})
    assert len(findings) == 1
    assert len(findings[0]["evidence"]) == 2


def test_cve_matches_explicit_product_map_and_rejection_clears_it(store):
    record = {"cveMetadata": {"cveId": "CVE-2026-12345", "state": "PUBLISHED"}, "containers": {"cna": {
        "affected": [{"vendor": "Vendor", "product": "Demo", "versions": [{"version": "1.2.0", "status": "affected"}]}]}}}
    store.put_cve(record, cve_identities(record))
    config = {"products": [{"ecosystem": "PyPI", "name": "demo-pkg", "vendor": "Vendor", "product": "Demo"}]}
    assert cve_observations(store, DEP, {}) == []
    assert cve_observations(store, DEP, config)[0]["affected"] is True
    record["cveMetadata"]["state"] = "REJECTED"
    store.put_cve(record, cve_identities(record))
    assert cve_observations(store, DEP, config) == []


def test_vendor_urgent_feed_and_unknown_api_versions():
    data = {"advisories": [{"id": "VENDOR-1", "modified": NOW, "ecosystem": "PyPI", "package": "demo-pkg",
                            "affected_versions": ["1.2.0"], "urgent": True, "fixed_versions": []}]}
    rows = vendor_observations("vendor:0", data, DEP)
    finding = merge_findings(rows, {})[0]
    assert finding["priority"] == "emergency"
    assert finding["fix_status"] == "no_confirmed_fix"
    assert finding["action"] == "investigate_mitigation"


def test_github_malware_and_withdrawal():
    record = {"ghsa_id": "GHSA-malware", "type": "malware", "severity": "low", "vulnerabilities": [
        {"package": {"ecosystem": "pip", "name": "Demo_Pkg"}, "vulnerable_version_range": "<1.3"}]}
    assert merge_findings(github_observations([record], DEP), {})[0]["priority"] == "emergency"
    record["withdrawn_at"] = NOW
    assert github_observations([record], DEP) == []


def scan(findings=None):
    data = [asdict(DEP)]
    return {"repo_id": "example", "checked_at": NOW, "complete": True, "findings": findings or [],
            "inventory": data, "inventory_digest": digest(data), "errors": []}


def validation(candidate):
    return {"inventory_digest": candidate["inventory_digest"], "tests_passed": True,
            "dependency_resolution_passed": True, "artifact_verified": True, "rollback_reviewed": True}


def gate(installed, candidate, **kwargs):
    return upgrade_gate(installed, candidate, released_at=NOW, now=NOW,
                        validation=kwargs.pop("validation", validation(candidate)), **kwargs)


def test_routine_update_waits_emergency_skips_only_waiting():
    candidate = scan()
    assert not gate(scan(), candidate)["allowed"]
    emergency = scan([{"priority": "emergency"}])
    assert gate(emergency, candidate)["allowed"]
    invalid = validation(candidate)
    invalid["tests_passed"] = False
    assert not gate(emergency, candidate, validation=invalid)["allowed"]


@pytest.mark.parametrize("failure", ["vulnerable", "unknown", "stale", "incomplete", "different_repo", "different_validation"])
def test_emergency_does_not_override_candidate_safety(failure):
    installed, candidate = scan([{"priority": "emergency"}]), scan()
    report = validation(candidate)
    if failure == "vulnerable":
        candidate["findings"] = [{"priority": "emergency"}]
    elif failure == "unknown":
        candidate["findings"] = [{"priority": "investigate"}]
    elif failure == "stale":
        candidate["checked_at"] = "2026-10-30T00:00:00Z"
    elif failure == "incomplete":
        candidate["complete"] = False
    elif failure == "different_repo":
        candidate["repo_id"] = "other"
    elif failure == "different_validation":
        report["inventory_digest"] = "other"
    assert not gate(installed, candidate, validation=report)["allowed"]


def test_tampered_inventory_cannot_reuse_validation():
    candidate = scan()
    report = validation(candidate)
    candidate["inventory"][0]["version"] = "9.9.9"
    assert not gate(scan([{"priority": "emergency"}]), candidate, validation=report)["allowed"]


def test_repeated_reintroduction_is_not_lost_by_deduplication(tmp_path, store):
    root = write_uv(tmp_path / "repo")
    feeds = FakeFeeds()
    run_security_check({"example": root}, {}, store, feeds, NOW)
    feeds.record = None
    run_security_check({"example": root}, {}, store, feeds, NOW)
    feeds.record = advisory()
    run_security_check({"example": root}, {}, store, feeds, NOW)
    assert len(store.events()) == 3


def test_config_rejects_credentials_in_feed_url(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"vendor_feeds": ["https://user:secret@example.org/feed"]}))
    with pytest.raises(SecurityError, match="credentials"):
        load_config(path)
