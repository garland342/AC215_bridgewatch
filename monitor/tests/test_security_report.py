"""Display semantics: duplicate locations, current state, freshness and exports."""

import copy
import json
import os
import sqlite3

import pytest

from bridgewatch_monitor import cli
from bridgewatch_monitor.security.report import present_report, render_text, report_snapshot, repository_report
from bridgewatch_monitor.security.store import SecurityStore

NOW = "2026-11-10T12:00:00+00:00"


def finding(lockfile, *, priority="emergency", affected=True):
    return {"key": lockfile, "advisory_id": "GHSA-example", "aliases": ["GHSA-example"],
            "dependency": {"repo_id": "demo", "ecosystem": "PyPI", "name": "example-package", "version": "1.0", "lockfile": lockfile},
            "severity": "critical", "priority": priority, "affected": affected,
            "known_exploited": False, "bypass_wait": priority == "emergency", "fixed_versions": ["1.1"],
            "evidence": [{"source": "osv", "advisory_id": "GHSA-example", "modified": NOW,
                          "title": "Example vulnerability", "references": ["https://example.org/advisory", "javascript:alert(1)"]}]}


def scan():
    return {"repo_id": "demo", "checked_at": NOW, "complete": True, "errors": [],
            "inventory": [], "findings": [finding("monitor/uv.lock"), finding("rag/uv.lock")]}


def run():
    return {"checked_at": NOW, "complete": True, "repo_ids": ["demo"], "errors": [],
            "feeds": {"osv": {"last_success": NOW, "error": None}}}


def test_group_same_advisory_package_version_with_all_locations():
    report = repository_report(scan())
    assert report["summary"]["findings"] == 1
    assert report["summary"]["finding_occurrences"] == 2
    assert report["summary"]["by_priority"]["emergency"] == 1
    row = report["findings"][0]
    assert row["locations"] == ["monitor/uv.lock", "rag/uv.lock"]
    assert len(row["sources"]) == 1
    assert row["references"] == ["https://example.org/advisory"]
    assert "evidence" not in row


def test_distinct_installed_versions_stay_separate():
    original = scan()
    original["findings"][1]["dependency"]["version"] = "0.9"
    assert repository_report(original)["summary"]["findings"] == 2


def test_uncertain_applicability_never_suggests_direct_upgrade():
    original = scan()
    original["findings"] = [finding("uv.lock", priority="investigate", affected=None)]
    row = repository_report(original)["findings"][0]
    assert row["applicability"] == "needs_review"
    assert row["action"]["code"] == "confirm_applicability"
    assert row["action"]["bypass_wait"] is False


def test_healthy_scan_with_emergency_is_not_shown_as_no_findings():
    report = present_report(report_snapshot([scan()], run()), now=NOW)
    text = render_text(report)
    assert "COMPLETE" in text and "[EMERGENCY]" in text
    assert "Findings: 1 unique | Dependency locations: 2" in text
    assert '"events"' not in text and '"evidence"' not in text


def test_stale_and_inactive_are_distinct_and_do_not_mutate_saved_data():
    snapshot = report_snapshot([scan()], run())
    before = copy.deepcopy(snapshot)
    report = present_report(snapshot, now="2026-11-10T13:00:00Z")
    assert report["status"] == "stale" and report["repositories"][0]["status"] == "stale"
    assert snapshot == before
    snapshot["active_repo_ids"] = []
    report = present_report(snapshot, now=NOW)
    assert report["repositories"][0]["status"] == "inactive"


def test_no_scan_is_not_zero_vulnerabilities_success():
    report = present_report(report_snapshot([], {}), now=NOW)
    assert report["status"] == "not_scanned"
    assert report["scan_complete"] is False


def test_report_projection_and_old_database_upgrade(tmp_path):
    store = SecurityStore(tmp_path)
    store.save_scan(scan())
    store.put("last_run", run())
    assert store.get("security_report")["repositories"][0]["summary"]["findings"] == 1
    with store.db:
        store.db.execute("DELETE FROM kv WHERE key='security_report'")
    store.close()
    store = SecurityStore(tmp_path)
    assert store.get("security_report")["schema_version"] == 1
    store.close()


@pytest.mark.skipif(os.geteuid() == 0, reason="Root bypasses filesystem write permissions")
@pytest.mark.parametrize("writer_open", [False, True])
@pytest.mark.parametrize("legacy_wal", [False, True])
def test_report_readable_on_read_only_storage(tmp_path, writer_open, legacy_wal):
    store = SecurityStore(tmp_path)
    store.save_scan(scan())
    store.put("last_run", run())
    if legacy_wal:
        store.db.execute("PRAGMA journal_mode=WAL")
        store.close()
        store = SecurityStore(tmp_path)
    if not writer_open:
        store.close()
    database = tmp_path / "security.sqlite3"
    database.chmod(0o444)
    tmp_path.chmod(0o555)
    try:
        reader = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        try:
            row = reader.execute("SELECT value FROM kv WHERE key='security_report'").fetchone()
            assert json.loads(row[0])["repositories"][0]["summary"]["findings"] == 1
        finally:
            reader.close()
    finally:
        tmp_path.chmod(0o700)
        database.chmod(0o600)
        if writer_open:
            store.close()


def test_status_json_is_display_contract_raw_preserves_gate_input(tmp_path, capsys, monkeypatch):
    from bridgewatch_monitor.security import cli as security_cli
    monkeypatch.setattr(security_cli, "now", lambda: NOW)
    store = SecurityStore(tmp_path)
    store.save_scan(scan())
    store.put("last_run", run())
    store.close()
    for format in ("text", "json", "raw"):
        assert cli.main(["security-status", "--repo-id", "demo", "--data-dir", str(tmp_path), "--format", format]) == 0
        output = capsys.readouterr().out
        if format == "text":
            assert "[EMERGENCY]" in output
        elif format == "json":
            assert json.loads(output)["repositories"][0]["summary"]["findings"] == 1
        else:
            assert len(json.loads(output)["findings"]) == 2


def test_old_inactive_scan_does_not_fail_worker_health(tmp_path, monkeypatch, capsys):
    from bridgewatch_monitor.security import cli as security_cli
    monkeypatch.setattr(security_cli, "now", lambda: NOW)
    store = SecurityStore(tmp_path)
    store.save_scan(scan())
    store.put("last_run", {**run(), "repo_ids": []})
    store.close()
    assert cli.main(["security-status", "--data-dir", str(tmp_path)]) == 0
    assert "INACTIVE" in capsys.readouterr().out
    assert cli.main(["security-status", "--repo-id", "demo", "--data-dir", str(tmp_path)]) == 1


def test_terminal_control_characters_are_removed():
    original = scan()
    original["repo_id"] = "bad\x1b[31m\nname"
    text = render_text(present_report(report_snapshot([original], run()), now=NOW))
    assert "\x1b" not in text


def test_malformed_reference_does_not_break_report_publication():
    original = scan()
    original["findings"][0]["evidence"][0]["references"].extend([
        "https://[broken", "https://user:password@example.org", "https://example.org/\x1b"])
    assert repository_report(original)["findings"][0]["references"] == ["https://example.org/advisory"]
