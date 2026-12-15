"""Security draft planning against the real package registry and fake advisory services."""

import json
from datetime import UTC, datetime
from unittest.mock import Mock

import pytest
from test_security import FakeFeeds, advisory

from bridgewatch_monitor.security.check import run_security_check
from bridgewatch_monitor.security.connected import display_snapshot
from bridgewatch_monitor.security.inventory import Dependency, read_inventory
from bridgewatch_monitor.security.remediation import QUEUE, declared_paths, plans, registry, sync
from bridgewatch_monitor.security.store import SecurityStore

REPO = "org/demo"


@pytest.fixture
def scenario(tmp_path):
    (tmp_path / "requirements.txt").write_text("Requests==1.2.0\n")
    inventory = read_inventory(tmp_path, REPO)
    inventory.commit = "a" * 40
    inventory.integrations = ["requests"]
    feeds = FakeFeeds()
    feeds.record["affected"][0]["package"]["name"] = "requests"
    second = advisory("high")
    second.update(id="GHSA-other", aliases=["CVE-2026-99999"])
    second["affected"][0]["package"]["name"] = "requests"
    second["affected"][0]["ranges"][0]["events"][1]["fixed"] = "1.3.0"
    feeds.osv = lambda deps: {deps[0].query_key: [feeds.record, second]}
    feeds.json = Mock(return_value={"results": [{}]})
    now = datetime.now(UTC).isoformat()
    store = SecurityStore(tmp_path, active_only=True)
    store.put("cve_checkpoint", now)
    repos = {REPO: inventory}
    evidence = {}
    run_security_check(repos, {}, store, feeds, now, evidence=evidence)
    yield display_snapshot(store), repos, feeds, store, evidence, {}
    store.close()


def test_registry_partition_and_lock_proof():
    assert registry()["npm", "openai"] == "openai-node"
    assert registry()["pypi", "openai"] == "openai"
    repo = Mock(direct=[])
    args = repo, "npm", "openai", "1.2.3", ["web/package-lock.json"]
    assert not declared_paths(*args)
    repo.direct = [Dependency(REPO, "npm", "openai", "1.2.3", "web/package.json").to_dict()]
    assert declared_paths(*args) == ["web/package.json"]


@pytest.mark.parametrize(
    "case",
    [
        "unsupported",
        "unsubscribed",
        "transitive",
        "estimated",
        "range",
        "sbom",
        "low",
        "medium",
        "unknown",
        "no fix",
        "stale evidence",
        "outage",
        "osv error",
    ],
)
def test_no_invalid_drafts(scenario, case):
    report, repos, client, _, evidence, _ = scenario
    (row,) = report["repositories"]
    for finding in row["findings"]:
        if case == "unsupported":
            finding["package"]["name"] = "other"
        if case == "unsubscribed":
            repos[REPO].integrations = []
        if case == "transitive":
            finding["locations"] = ["uv.lock"]
        if case in ("estimated", "range", "sbom"):
            finding["package"]["version_basis"] = case
        if case in ("low", "medium", "unknown"):
            finding["severity"] = case
        if case == "no fix":
            finding["reported_fixed_versions"] = []
        if case == "stale evidence":
            repos[REPO].dependencies = []
        if case == "outage":
            evidence.clear()
        if case == "osv error":
            client.json.side_effect = ValueError()
    assert not list(plans(*scenario))


def test_group_existing_findings_result_and_resolution(scenario):
    report, repos, _, _, _, _ = scenario
    bucket = Mock()
    bucket.get_blob.return_value = None
    sync(bucket, *scenario)
    bucket.blob.assert_called_once_with(QUEUE)
    (job,) = json.loads(bucket.blob.return_value.upload_from_string.call_args.args[0])["jobs"]
    assert job["advisories"] == ["CVE-2026-12345", "CVE-2026-99999"]
    assert job["paths"] == ["requirements.txt"] and job["target"] == "1.3.0"
    (row,) = report["repositories"]
    assert all(f["remediation"]["status"] == "queued" for f in row["findings"])
    url = f"https://github.com/{REPO}/pull/7"
    bucket.get_blob.return_value = Mock()
    bucket.get_blob.return_value.download_as_bytes.return_value = json.dumps({"status": "pr", "url": url})
    sync(bucket, *scenario)
    assert all(f["remediation"]["url"] == url for f in row["findings"])
    assert not json.loads(bucket.blob.return_value.upload_from_string.call_args.args[0])["jobs"]
    row["findings"] = []
    sync(bucket, *scenario)
    assert "resolved_remediations" not in row
    repos[REPO].commit = "b" * 40
    repos[REPO].dependencies = [Dependency(REPO, "PyPI", "requests", "1.3.0", "requirements.txt")]
    sync(bucket, *scenario)
    assert row["resolved_remediations"][0]["url"] == url


def test_unsafe_candidates_do_not_clear_current_alert(scenario):
    report, _, client, _, _, _ = scenario
    client.json.return_value = {"results": [{"vulns": [{"id": "GHSA-other"}]}]}
    assert not list(plans(*scenario))
    assert report["repositories"][0]["findings"][0]["remediation"]["status"] == "review"


def test_full_snapshot_contains_status_but_no_work_order(scenario):
    from bridgewatch_monitor.security.cloud import publish

    _, repos, client, store, evidence, config = scenario
    bucket = Mock()
    bucket.get_blob.return_value = None
    blobs = {key: Mock() for key in (QUEUE, "security-report.json")}
    bucket.blob.side_effect = blobs.__getitem__
    publish(bucket, store, drafts=(repos, client, evidence, config))
    report = json.loads(blobs["security-report.json"].upload_from_string.call_args.args[0])
    assert report["repositories"][0]["findings"][0]["remediation"] == {"status": "queued", "target": "1.3.0"}
    assert "jobs" not in report
    assert blobs[QUEUE].upload_from_string.call_count == 1
