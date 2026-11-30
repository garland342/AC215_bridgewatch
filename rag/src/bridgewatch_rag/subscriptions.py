"""Read which repositories are subscribed to upstream changes, for the dashboard.

Two files, mounted read-only into the API's container, both written by other
services: the monitor's ``subscribers.json`` (who is subscribed to which
integrations, and how changes are delivered) and the hosted analysis
worker's ``reports.jsonl`` (the GitHub issue that reported each change). No
monitor or agent code is imported, and nothing is written or fetched.

A missing ``subscribers.json`` means subscriptions are not configured here,
which is an empty state, not an error. A file that exists but cannot be read
is reported as unavailable (503) rather than shown as "no subscriptions".
"""

import json
from pathlib import Path

from fastapi import HTTPException

from bridgewatch_rag import config

# Latest reports shown per repository.
REPORTS_PER_REPOSITORY = 5


def read_subscriptions(
    subscribers_path: Path | None = None, reports_path: Path | None = None
) -> dict:
    subscribers_path = subscribers_path or config.SUBSCRIBERS_PATH
    reports_path = reports_path or config.SUBSCRIPTION_REPORTS_PATH
    if not subscribers_path.exists():
        return {"configured": False, "subscriptions": []}
    try:
        data = json.loads(subscribers_path.read_text(encoding="utf-8"))
        entries = data["subscribers"]
        if not isinstance(entries, list):
            raise ValueError("subscribers must be a list")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise HTTPException(503, "The subscriber list is unavailable") from error

    reports: dict[str, list[dict]] = {}
    for record in _read_reports(reports_path):
        reports.setdefault(record["repository"], []).append(record)

    subscriptions = []
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("repository"), str):
            continue
        repository = entry["repository"]
        latest = sorted(reports.get(repository, []), key=lambda record: record["reported_at"], reverse=True)
        subscriptions.append({
            "repository": repository,
            "url": f"https://github.com/{repository}",
            "integrations": [name for name in entry.get("integrations", []) if isinstance(name, str)],
            "delivery": entry.get("delivery", "dispatch"),
            "since": entry.get("since"),
            "notes": entry.get("notes"),
            "reports": latest[:REPORTS_PER_REPOSITORY],
        })
    return {"configured": True, "subscriptions": subscriptions}


def _read_reports(path: Path) -> list[dict]:
    """Return valid report records; skip malformed lines (e.g. an interrupted append)."""
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise HTTPException(503, "Subscription reports are unavailable") from error
    records = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict) and all(
            isinstance(record.get(key), str) for key in ("repository", "change", "issue_url", "reported_at")
        ) and record["issue_url"].startswith("https://github.com/"):
            records.append(record)
    return records
