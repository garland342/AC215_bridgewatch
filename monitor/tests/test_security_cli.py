import json
from argparse import Namespace
from datetime import datetime, timedelta, timezone

import pytest

from bridgewatch_monitor import cli
from bridgewatch_monitor.security import cli as security_cli
from bridgewatch_monitor.security.inventory import SecurityError
from bridgewatch_monitor.security.store import SecurityStore


def test_security_command_requires_repository(tmp_path, capsys):
    assert cli.main(["security-check", "--data-dir", str(tmp_path)]) == 2
    assert "provide --repo" in capsys.readouterr().err
    store = SecurityStore(tmp_path)
    assert store.get("last_run")["complete"] is False
    store.close()


def test_worker_interval_cannot_follow_long_adaptive_schedule(capsys):
    assert cli.main(["security-watch", "--interval", "86400"]) == 2
    assert "between 60 and 600" in capsys.readouterr().err


def test_concurrent_security_check_fails_without_writing_state(tmp_path):
    with security_cli.scanner_lock(tmp_path):
        with pytest.raises(SecurityError, match="another"):
            with security_cli.scanner_lock(tmp_path):
                pass


def test_status_detects_stopped_worker(tmp_path, capsys):
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    store = SecurityStore(tmp_path)
    store.put("last_run", {"complete": True, "checked_at": old})
    store.close()
    assert cli.main(["security-status", "--data-dir", str(tmp_path), "--format", "raw"]) == 1
    assert json.loads(capsys.readouterr().out)["stale"] is True


def test_status_invalidates_repo_after_worker_failure(tmp_path, capsys):
    now = datetime.now(timezone.utc).isoformat()
    store = SecurityStore(tmp_path)
    store.put("scan:example", {"repo_id": "example", "complete": True, "checked_at": now})
    store.put("last_run", {"complete": False, "checked_at": now})
    store.close()
    assert cli.main(["security-status", "--repo-id", "example", "--data-dir", str(tmp_path), "--format", "raw"]) == 1
    assert json.loads(capsys.readouterr().out)["complete"] is False


def test_discovery_reports_missing_uploaded_source(tmp_path):
    (tmp_path / "repo").mkdir()
    assert security_cli.repositories(Namespace(repo=[], repos_dir=tmp_path)) == {"repo": tmp_path / "repo" / "src"}


def test_events_resume_cursor(tmp_path, capsys):
    store = SecurityStore(tmp_path)
    store.save_scan({"repo_id": "r", "checked_at": "2026-10-31T00:00:00Z", "findings": [], "errors": ["outage"]})
    store.close()
    assert cli.main(["security-events", "--data-dir", str(tmp_path)]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["next_after"] == 1
    assert cli.main(["security-events", "--data-dir", str(tmp_path), "--after", "1"]) == 0
    assert json.loads(capsys.readouterr().out)["events"] == []


def test_watch_continues_after_emergency_and_error(monkeypatch):
    codes = iter([3, 1, 0])
    calls = []
    def check(args):
        calls.append(next(codes))
    def sleep(seconds):
        if len(calls) == 3:
            raise KeyboardInterrupt
    monkeypatch.setattr(security_cli, "run_check", check)
    monkeypatch.setattr(security_cli.time, "sleep", sleep)
    assert security_cli.run_watch(Namespace(interval=300)) == 0
    assert calls == [3, 1, 0]
