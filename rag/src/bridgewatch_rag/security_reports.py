"""Read the monitor's versioned display report from its shared read-only volume.

No monitor imports, external feed requests, or dependency policy evaluation run
in the API. Freshness is evaluated at request time so stopped workers go stale.
"""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from bridgewatch_rag import config


def _date(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def read_reports(repo_id: str | None = None, *, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    path = config.MONITOR_DATA_DIR / "security.sqlite3"
    report = None
    if path.exists():
        try:
            # mode=ro is required: an API read must never create an empty DB or
            # change the monitor's state. Keep transactions short for WAL writers.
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
        active = set(report.pop("active_repo_ids", []))
        for repo in report["repositories"]:
            date = _date(repo.get("checked_at"))
            age = (now - date).total_seconds() if date else None
            repo["status"] = (
                "inactive" if repo["repo_id"] not in active else
                "not_scanned" if date is None else
                "stale" if age is None or not 0 <= age <= max_age or not fresh else
                "incomplete" if not repo["scan_complete"] or not report["scan_complete"] else "complete"
            )
        return report
    except (KeyError, TypeError, ValueError, AttributeError) as error:
        raise HTTPException(503, "Security report is malformed") from error
