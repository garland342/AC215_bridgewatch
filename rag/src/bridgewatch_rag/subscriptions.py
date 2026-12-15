"""Read which repositories are subscribed to upstream changes, for the dashboard.

Files mounted read-only into the API's container, all written by other
services: the monitor's ``subscribers.json`` (who is subscribed to which
integrations, and how changes are delivered) and the hosted analysis
worker's review records (the issue or pull request that reported each
change): one file per repository in ``outbox/reports/``, plus the older
shared ``outbox/reports.jsonl``, which is still read so earlier reports keep
showing. No monitor or agent code is imported, and nothing is written.

Only what the page shows is returned. Internal routing fields of a
subscriber entry stay in the file: ``delivery`` (how ``notify`` sends a
change: ``hosted`` analysis, or ``dispatch`` to the repository's own GitHub
Action) and ``installation_id`` (which App installation the worker uses).

A missing ``subscribers.json`` means subscriptions are not configured here,
which is an empty state, not an error. A file that exists but cannot be read
is reported as unavailable (503) rather than shown as "no subscriptions".

Each repository's reports show one line per upstream change: the newest
report for each ``event_id``. A change can be reported more than once (a
retried or repeated analysis appends another line), and the latest line says
what the repository was last told about it.

The response also includes:

- ``versions``: the exact version the repository pins per integration. A
  release at or below it is not reported, so it explains why a release
  produced no issue.
- ``install_url``: where the Install button points, built from
  ``BRIDGEWATCH_APP_SLUG`` (``None`` when unset, which hides the button).
- ``supported``: every package BridgeWatch watches (from the monitor's
  ``sources.json``), so someone can see before installing whether their
  dependencies are covered. Evidence-only sources (API specs) are left out:
  nobody is subscribed to them. A missing or unreadable file gives ``[]``;
  the list is informational, so it never fails the whole response.
"""

import hashlib
import json
import re
import time
from datetime import UTC, datetime
from pathlib import Path

from fastapi import HTTPException

from bridgewatch_rag import config

# Latest reports shown per repository.
REPORTS_PER_REPOSITORY = 5

# GitHub App slugs are lower-case letters, digits and hyphens. Checked so a
# misconfigured value can't put arbitrary text into the link the page renders.
APP_SLUG_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{0,99}$")


def install_url(slug: str | None = None) -> str | None:
    """The GitHub page where an account installs the App and picks repositories, or ``None``."""
    slug = config.APP_SLUG if slug is None else slug
    if not slug or not APP_SLUG_PATTERN.match(slug):
        return None
    return f"https://github.com/apps/{slug}/installations/new"


def supported_packages(sources_path: Path | None = None) -> list[dict]:
    """The packages whose releases BridgeWatch reports, sorted by ecosystem and name."""
    sources_path = sources_path or config.SOURCES_PATH
    try:
        sources = json.loads(sources_path.read_text(encoding="utf-8"))["sources"]
    except (OSError, ValueError, KeyError, TypeError):
        return []
    packages = []
    for source in sources if isinstance(sources, list) else []:
        if not isinstance(source, dict) or source.get("notify") is False:
            continue
        for package in source.get("packages") or []:
            if isinstance(package, dict) and isinstance(package.get("name"), str):
                packages.append({
                    "integration": source.get("integration"),
                    "ecosystem": package.get("ecosystem"),
                    "name": package["name"],
                    "repository": source.get("repository"),
                })
    return sorted(packages, key=lambda p: (str(p["ecosystem"]), p["name"]))


# How long after a review was requested the next one is refused. Must match
# the monitor's installations.REVIEW_COOLDOWN_SECONDS, which enforces it.
REVIEW_COOLDOWN_SECONDS = 1_800


def review_state(outbox: Path, repository: str, now: float | None = None) -> dict:
    """Where the repository's upgrade review stands, for the dashboard's "Review now" button.

    Read from the monitor's outbox: an onboarding message still queued means
    a review is running (or about to); one the worker moved to ``done/`` or
    ``failed/`` less than the cooldown ago means the button isn't available
    yet. The file's time is when the review was requested.

    A queued review of a package a push just added
    (``onboarding.<owner>__<name>+<package>.json``) also shows as reviewing,
    but doesn't start the cooldown: that counts only full reviews, as the
    monitor's ``Store.last_review_request`` does.
    """
    stem = f"onboarding.{repository.replace('/', '__')}"
    name = f"{stem}.json"
    if (outbox / name).exists() or any(outbox.glob(f"{stem}+*.json")):
        return {"state": "reviewing"}
    times = [path.stat().st_mtime for path in (outbox / "done" / name, outbox / "failed" / name) if path.exists()]
    current = time.time() if now is None else now
    if times and current - max(times) < REVIEW_COOLDOWN_SECONDS:
        available = datetime.fromtimestamp(max(times) + REVIEW_COOLDOWN_SECONDS, UTC)
        return {"state": "cooldown", "available_at": available.strftime("%Y-%m-%dT%H:%M:%SZ")}
    return {"state": "ready"}


def subscriber_entries(subscribers_path: Path) -> list[dict] | None:
    """Shared roster for the repository and security pages, without loading agent reviews."""
    if not subscribers_path.exists():
        return None
    try:
        data = json.loads(subscribers_path.read_text(encoding="utf-8"))
        entries = data["subscribers"]
        if not isinstance(entries, list):
            raise ValueError("subscribers must be a list")
        return [item for item in entries if isinstance(item, dict) and isinstance(item.get("repository"), str)]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise HTTPException(503, "The subscriber list is unavailable") from error


def read_subscriptions(
    subscribers_path: Path | None = None, reports_path: Path | None = None, sources_path: Path | None = None
) -> dict:
    subscribers_path = subscribers_path or config.SUBSCRIBERS_PATH
    reports_path = reports_path or config.SUBSCRIPTION_REPORTS_PATH
    link = install_url()
    supported = supported_packages(sources_path)
    entries = subscriber_entries(subscribers_path)
    if entries is None:
        return {"configured": False, "install_url": link, "supported": supported, "subscriptions": []}

    # Newest report per (repository, upstream change). Keyed by event_id, the
    # change's stable id; a line without one falls back to its description.
    newest: dict[tuple[str, str], dict] = {}
    for record in read_report_records(reports_path):
        key = (record["repository"], record.get("event_id") or record["change"])
        if key not in newest or record["reported_at"] > newest[key]["reported_at"]:
            newest[key] = record
    reports: dict[str, list[dict]] = {}
    for record in newest.values():
        reports.setdefault(record["repository"], []).append(record)

    subscriptions = []
    for entry in entries:
        repository = entry["repository"]
        latest = sorted(reports.get(repository, []), key=lambda record: record["reported_at"], reverse=True)
        versions = entry.get("versions")
        subscriptions.append({
            "repository": repository,
            "url": f"https://github.com/{repository}",
            "integrations": [name for name in entry.get("integrations", []) if isinstance(name, str)],
            "since": entry.get("since"),
            "notes": entry.get("notes"),
            "versions": {
                name: version for name, version in (versions.items() if isinstance(versions, dict) else ())
                if isinstance(name, str) and isinstance(version, str)
            },
            "reports": [summary(record) for record in latest[:REPORTS_PER_REPOSITORY]],
            # Connected through the GitHub App (not added by hand): only those
            # can be reviewed on demand.
            "app_connected": isinstance(entry.get("installation_id"), int),
            "review": review_state(reports_path.parent, repository),
        })
    return {"configured": True, "install_url": link, "supported": supported, "subscriptions": subscriptions}


# A review record's large fields: shown on the review's own page, left out of lists.
DETAIL_FIELDS = ("report", "diff", "tool_calls", "commit")


def summary(record: dict) -> dict:
    """A review record without its large fields, plus whether a detail page has something to show."""
    light = {key: value for key, value in record.items() if key not in DETAIL_FIELDS}
    light["has_detail"] = isinstance(record.get("report"), str)
    return light


def review_id(record: dict) -> str:
    """A stable id for one review record, used in the dashboard's review links.

    Derived from what identifies the line (when, which change, which issue or
    PR), so it stays the same across reads without storing anything.
    """
    key = "|".join(str(record.get(name, "")) for name in ("repository", "reported_at", "event_id", "issue_url"))
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def read_report_records(reports_path: Path) -> list[dict]:
    """Every valid review record: the per-repository files and the older shared file.

    ``reports_path`` is the shared ``outbox/reports.jsonl``; the per-repository
    files are in ``outbox/reports/`` next to it. Each record gets an ``id``.
    """
    paths = [reports_path, *sorted((reports_path.parent / "reports").glob("*.jsonl"))]
    records = [record for path in paths for record in _read_reports(path)]
    for record in records:
        record["id"] = review_id(record)
    return records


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
            isinstance(record.get(key), str) for key in ("repository", "change", "reported_at")
        ) and _valid_link(record):
            records.append(record)
    return records


def _valid_link(record: dict) -> bool:
    """A GitHub issue or PR link, or none at all for a review that posted nothing.

    The worker posts nothing when a review finds the repository not affected
    (``kind: "none"``, ``issue_url: null``); every other record links to GitHub.
    """
    url = record.get("issue_url")
    if record.get("kind") == "none":
        return url is None
    return isinstance(url, str) and url.startswith("https://github.com/")
