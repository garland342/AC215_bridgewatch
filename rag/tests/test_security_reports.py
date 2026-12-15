import importlib.util
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from bridgewatch_rag import config
from bridgewatch_rag.main import app
from bridgewatch_rag.security_reports import read_reports

NOW = datetime(2026, 11, 10, 12, tzinfo=UTC)


def snapshot():
    return {"schema_version": 1, "checked_at": NOW.isoformat(), "scan_complete": True,
            "active_repo_ids": ["demo", "other"], "errors": [], "feeds": [],
            "repositories": [{"repo_id": repo, "checked_at": NOW.isoformat(), "scan_complete": True,
                              "errors": [], "inventory": {"package_versions": 0, "lockfiles": 0},
                              "summary": {"findings": 0, "finding_occurrences": 0, "known_exploited": 0,
                                          "by_priority": {"emergency": 0, "expedite": 0, "investigate": 0, "review": 0},
                                          "by_severity": {"critical": 0, "high": 0, "medium": 0, "low": 0, "unknown": 0}},
                              "findings": []} for repo in ("demo", "other")]}


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MONITOR_DATA_DIR", tmp_path)
    return tmp_path / "security.sqlite3"


def write_report(path, report):
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", ("security_report", json.dumps(report)))


def test_empty_monitor_returns_not_scanned_without_creating_database(storage):
    response = TestClient(app).get("/security/reports")
    assert response.status_code == 200
    assert response.json()["status"] == "not_scanned"
    assert response.json()["repositories"] == []
    assert not storage.exists()


def test_report_read_is_read_only_and_contains_only_requested_repository(storage):
    write_report(storage, snapshot())
    before = storage.read_bytes()
    report = read_reports("demo", now=NOW)
    assert report["status"] == "complete"
    assert [r["repo_id"] for r in report["repositories"]] == ["demo"]
    assert storage.read_bytes() == before
    assert "active_repo_ids" not in report


def test_api_accepts_cli_ids_and_disables_response_caching(storage):
    write_report(storage, snapshot())
    response = TestClient(app).get("/security/reports/demo")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["schema_version"] == 1
    assert TestClient(app).get("/security/reports/missing").status_code == 404


def test_stopped_worker_report_becomes_stale_on_read(storage):
    write_report(storage, snapshot())
    report = read_reports(now=NOW + timedelta(hours=1))
    assert report["status"] == "stale"
    assert all(r["status"] == "stale" for r in report["repositories"])
    assert report["scan_complete"] is True  # historical completion isn't current freshness


def test_failed_worker_invalidates_recent_repository_snapshot(storage):
    data = snapshot()
    data["scan_complete"] = False
    data["errors"] = [{"source": "cve", "error": "unavailable"}]
    write_report(storage, data)
    report = read_reports(now=NOW)
    assert report["status"] == "incomplete"
    assert report["repositories"][0]["status"] == "incomplete"


def test_inactive_repository_is_preserved_without_claiming_current_coverage(storage):
    data = snapshot()
    data["active_repo_ids"] = ["other"]
    write_report(storage, data)
    assert read_reports("demo", now=NOW)["repositories"][0]["status"] == "inactive"


@pytest.mark.parametrize("data", [[], {"schema_version": 2}, {"schema_version": 1, "checked_at": "invalid"}])
def test_malformed_report_is_unavailable_not_clean(storage, data):
    write_report(storage, data)
    assert TestClient(app).get("/security/reports").status_code == 503


def test_old_database_requests_projection_refresh(storage):
    with sqlite3.connect(storage) as db:
        db.execute("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT)")
        db.execute("INSERT INTO kv VALUES ('last_run', '{}')")
    response = TestClient(app).get("/security/reports")
    assert response.status_code == 503
    assert "security-status" in response.json()["detail"]


def test_corrupt_database_is_unavailable(storage):
    storage.write_text("not a SQLite database")
    assert TestClient(app).get("/security/reports").status_code == 503


@pytest.mark.parametrize("scenario", ["fresh", "stale", "incomplete", "inactive"])
def test_api_freshness_matches_monitor_contract(storage, scenario):
    # Load only the standard-library producer formatter; the API image does not
    # depend on the monitor package. This guards the two consumers' time rules.
    path = Path(__file__).resolve().parents[2] / "monitor/src/bridgewatch_monitor/security/report.py"
    spec = importlib.util.spec_from_file_location("monitor_report_contract", path)
    producer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(producer)
    scan = {"repo_id": "demo", "checked_at": NOW.isoformat(), "complete": True,
            "inventory": [], "errors": [], "findings": []}
    run = {"checked_at": NOW.isoformat(), "complete": scenario != "incomplete",
           "repo_ids": [] if scenario == "inactive" else ["demo"], "feeds": {}, "errors": []}
    now = NOW + timedelta(hours=1) if scenario == "stale" else NOW
    data = producer.report_snapshot([scan], run)
    write_report(storage, data)
    assert read_reports("demo", now=now) == producer.present_report(data, now=now.isoformat(), repo_id="demo")


def test_github_roster_pending_scans_and_removal(storage, monkeypatch):
    roster = storage.with_name("subscribers.json")
    published = storage.with_name("security-report.json")
    monkeypatch.setattr(config, "SUBSCRIBERS_PATH", roster)
    monkeypatch.setattr(config, "SECURITY_SNAPSHOT", str(published))
    roster.write_text(json.dumps({"subscribers": [{"repository": "org/demo"}, {"repository": "org/new"}]}))
    client = TestClient(app)
    pending = client.get("/security/reports").json()
    assert pending["github_repositories"] == ["org/demo", "org/new"]
    assert pending["status"] == "not_scanned"
    data = snapshot()
    data["active_repo_ids"] = ["org/demo", "org/gone"]
    for row, name in zip(data["repositories"], data["active_repo_ids"], strict=True):
        row["repo_id"] = name
    published.write_text(json.dumps(data))
    result = read_reports(now=NOW)
    assert result["status"] == "incomplete"
    assert [row["repo_id"] for row in result["repositories"]] == ["org/demo"]
    assert client.get("/security/reports/org/demo").status_code == 200
    assert client.get("/security/reports/org/gone").status_code == 404
    roster.unlink()
    assert client.get("/security/reports/org/demo").status_code == 404
    assert client.get("/security/reports").json()["repositories"] == []
    published.write_text("broken")
    assert client.get("/security/reports").status_code == 503
    assert not storage.exists()


def test_only_matching_heartbeat_refreshes_snapshot(storage, monkeypatch):
    roster = storage.with_name("subscribers.json")
    published = storage.with_name("security-report.json")
    heartbeat = storage.with_name("security-report.json.heartbeat.json")
    monkeypatch.setattr(config, "SUBSCRIBERS_PATH", roster)
    monkeypatch.setattr(config, "SECURITY_SNAPSHOT", str(published))
    roster.write_text(json.dumps({"subscribers": [{"repository": "org/demo"}]}))
    data = snapshot()
    data["repositories"][0]["repo_id"] = "org/demo"
    data["active_repo_ids"] = ["org/demo"]
    data["snapshot_id"] = "current"
    data["scan_complete"] = False
    data["feeds"] = [{"status": status, "last_success_at": NOW.isoformat()} for status in ("ok", "error")]
    published.write_text(json.dumps(data))
    later = NOW + timedelta(hours=1)
    for value in ["broken", '{"snapshot_id":"current"}',
                  json.dumps({"snapshot_id": "other", "checked_at": later.isoformat()}),
                  json.dumps({"snapshot_id": "current", "checked_at": (later + timedelta(hours=1)).isoformat()})]:
        heartbeat.write_text(value)
        assert read_reports(now=later)["status"] == "stale"
    heartbeat.write_text(json.dumps({"snapshot_id": "current", "checked_at": later.isoformat()}))
    report = read_reports(now=later)
    assert report["status"] == "incomplete"
    assert "snapshot_id" not in report
    assert report["repositories"][0]["checked_at"] == later.isoformat()
    assert [f["last_success_at"] for f in report["feeds"]] == [later.isoformat(), NOW.isoformat()]
    assert read_reports(now=later + timedelta(hours=1))["status"] == "stale"


def test_inventory_issue_only_affects_its_repository(storage):
    data = snapshot()
    data["scan_complete"] = False
    data["repositories"][1]["scan_complete"] = False
    write_report(storage, data)
    result = read_reports(now=NOW)
    assert result["status"] == "incomplete"
    assert [row["status"] for row in result["repositories"]] == ["complete", "incomplete"]
    assert read_reports("demo", now=NOW)["repositories"][0]["status"] == "complete"
