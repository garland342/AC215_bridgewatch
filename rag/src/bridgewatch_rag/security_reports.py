"""Read the monitor's versioned display report from its shared read-only volume.

No monitor imports, external feed requests, or dependency policy evaluation run
in the API. Freshness is evaluated at request time so stopped workers go stale.
"""

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import HTTPException

from bridgewatch_rag import config
from bridgewatch_rag.subscriptions import subscriber_entries


def _date(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _apply_heartbeat(report, path, now):
    signature = report.pop("snapshot_id", None)
    if not signature:
        return
    try:
        beat = json.loads(path.with_name(path.name + ".heartbeat.json").read_text(encoding="utf-8"))
        original = report["checked_at"]
        if beat["snapshot_id"] != signature or not _date(original) < _date(beat["checked_at"]) <= now:
            return
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return  # Missing or invalid heartbeat leaves the original expiry intact.
    report["checked_at"] = beat["checked_at"]
    for row in report["repositories"]:
        if row["checked_at"] == original:
            row["checked_at"] = beat["checked_at"]
    for feed in report["feeds"]:
        if feed["status"] == "ok" and feed["last_success_at"] == original:
            feed["last_success_at"] = beat["checked_at"]


def read_reports(repo_id: str | None = None, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    path = config.MONITOR_DATA_DIR / "security.sqlite3"
    report = None
    roster = None
    if config.SECURITY_SNAPSHOT:
        entries = subscriber_entries(config.SUBSCRIBERS_PATH) or []
        roster = [entry["repository"] for entry in entries]
        try:
            report = json.loads(Path(config.SECURITY_SNAPSHOT).read_text(encoding="utf-8"))
            if not isinstance(report, dict):
                raise ValueError("Expected a security snapshot")
        except FileNotFoundError:
            pass  # Newly deployed worker, still awaiting its first scan.
        except (OSError, ValueError) as error:
            raise HTTPException(503, "Security snapshot is unavailable") from error
    elif path.exists():
        try:
            # mode=ro is required: an API read must never create an empty DB or
            # change the monitor's state. Keep transactions short for the writer.
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                row = db.execute("SELECT value FROM kv WHERE key=?", ("security_report",)).fetchone()
                if row:
                    report = json.loads(row[0])
                elif db.execute("SELECT 1 FROM kv WHERE key='last_run'").fetchone():
                    raise HTTPException(503, "Security report needs refresh; run security-status with the updated monitor")
        except (OSError, sqlite3.Error, ValueError) as error:
            raise HTTPException(503, "Security report storage is unavailable") from error
    if report is None:
        report = {"schema_version": 1, "checked_at": None, "scan_complete": False,
                  "active_repo_ids": [], "errors": [], "feeds": [], "repositories": []}
    if not isinstance(report, dict) or report.get("schema_version") != 1:
        raise HTTPException(503, "Unsupported security report schema")
    try:
        if roster is not None:
            _apply_heartbeat(report, Path(config.SECURITY_SNAPSHOT), now)
            # Reconcile on every request, including individual lookups. An uninstalled
            # repository must disappear even if the worker has stopped.
            report["github_repositories"] = roster
            allowed = set(roster).intersection(report["active_repo_ids"])
            report["repositories"] = [r for r in report["repositories"] if r["repo_id"] in allowed]
            if set(roster) != {r["repo_id"] for r in report["repositories"]}:
                report["scan_complete"] = False
            if repo_id is not None:
                report["github_repositories"] = [name for name in roster if name == repo_id]
        checked = _date(report.get("checked_at"))
        age = (now - checked).total_seconds() if checked else None
        max_age = config.SECURITY_REPORT_MAX_AGE_SECONDS
        fresh = age is not None and 0 <= age <= max_age
        report["generated_at"] = now.isoformat()
        report["status"] = "not_scanned" if checked is None else "stale" if not fresh else "complete" if report["scan_complete"] else "incomplete"
        report["freshness"] = {"age_seconds": round(age) if age is not None else None,
                               "max_age_seconds": max_age,
                               "expires_at": (checked + timedelta(seconds=max_age)).isoformat() if checked else None}
        if repo_id is not None:
            report["repositories"] = [r for r in report["repositories"] if r["repo_id"] == repo_id]
            if not report["repositories"]:
                raise HTTPException(404, "No security scan recorded for this repository")
        shared_failure = bool(report["errors"]) or any(f["status"] == "error" for f in report["feeds"])
        active = set(report.pop("active_repo_ids", []))
        for repo in report["repositories"]:
            date = _date(repo.get("checked_at"))
            age = (now - date).total_seconds() if date else None
            repo["status"] = (
                "inactive" if repo["repo_id"] not in active else
                "not_scanned" if date is None else
                "stale" if age is None or not 0 <= age <= max_age or not fresh else
                "incomplete" if not repo["scan_complete"] or shared_failure else "complete"
            )
        return report
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise HTTPException(503, "Security report is malformed") from error
