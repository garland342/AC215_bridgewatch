"""One connected repository, for the dashboard's repository and review pages.

``GET /repositories/{owner}/{name}`` answers "where does this repository
stand?": each watched package with the version it pins, the latest release,
and a status from the newest review that covered it, plus the repository's
review history. ``GET /repositories/{owner}/{name}/reviews/{id}`` returns one
review in full: the agent's report and the proposed change as a diff.

Read from the same files as ``/subscriptions`` (see ``subscriptions.py``):
the monitor's ``subscribers.json``, the worker's review records, and the
monitor's ``sources.json`` (which package each integration is). Latest
versions come from PyPI/npm (``registry.py``).

A package's status, in order of precedence:

- ``reviewing``: a review of the repository is running and the package is behind;
- ``affected``: the newest review covering it opened a pull request (still
  shown after a newer release: Bridgewatch updates that PR), or its verdict
  was "affected";
- ``up_to_date``: it pins the latest release (or newer);
- ``blocked`` / ``not_affected``: the newest review's verdict, if that review
  covered the latest release;
- ``reported``: an older review without a verdict line opened an issue;
- ``update_available``: behind, and no review has covered the latest release yet;
- ``unknown``: the pinned or latest version isn't known.

Which review a package's status comes from: the newest review covering it,
except that an open Bridgewatch pull request for this package alone wins over
newer reviews while the repository pins a version below the PR's target. A
pull request means a review found code that the upgrade breaks; a later review
of the same unchanged code that misses the break (agent runs are not
deterministic) must not hide it. Once the PR is merged, the pin reaches the
target and the newest review counts again. A PR covering several packages
("Review now") doesn't record which of them broke the code, so for those the
newest review counts, as before.

Reviews recorded before the per-repository files carry no ``upgrades``; which
packages they covered is read from their one-line description instead
("openai release v3.68.0", "openai 3.36.0 → 3.68.0, pydantic 2.13.5 → 2.14.4").
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from fastapi import HTTPException

from bridgewatch_rag import config
from bridgewatch_rag.registry import LatestLookup, is_at_least, latest_version, latest_versions
from bridgewatch_rag.subscriptions import read_report_records, review_state, summary, supported_packages

# GitHub owner and repository names: letters, digits, "-", "_" and ".".
NAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
REVIEW_ID_PATTERN = re.compile(r"^[0-9a-f]{16}$")
# Reviews listed on the repository page, newest first.
REVIEWS_SHOWN = 50

# "openai release v3.68.0" and "openai 3.36.0 → 3.68.0" (one per comma-separated part).
_RELEASE = re.compile(r"^(?P<integration>\S+) release v?(?P<to>\S+)$")
_UPGRADE = re.compile(r"^(?P<integration>\S+) (?P<from>\S+) → (?P<to>\S+)$")


def covered(record: dict) -> dict[str, str | None]:
    """The integrations a review covered, each with the version it reviewed up to (if known)."""
    upgrades = record.get("upgrades")
    if isinstance(upgrades, list) and upgrades:
        return {
            item["integration"]: item.get("to") if isinstance(item.get("to"), str) else None
            for item in upgrades
            if isinstance(item, dict) and isinstance(item.get("integration"), str)
        }
    result: dict[str, str | None] = {}
    for part in str(record.get("change", "")).split(", "):
        match = _RELEASE.match(part) or _UPGRADE.match(part)
        if match:
            result[match["integration"]] = match["to"]
    return result


def package_status(pinned: str | None, latest: str | None, review: dict | None, reviewed_to: str | None,
                   reviewing: bool) -> str:
    """One package's status; see the module docstring for the rules."""
    up_to_date = is_at_least(pinned, latest)
    if reviewing and not up_to_date:
        return "reviewing"
    if review is not None and review.get("kind") == "pull_request" and not up_to_date:
        return "affected"
    if up_to_date:
        return "up_to_date"
    if review is not None and (latest is None or reviewed_to is None or is_at_least(reviewed_to, latest)):
        verdict = review.get("verdict")
        if verdict in ("affected", "blocked", "not_affected"):
            return verdict
        return "reported"
    if pinned is None or latest is None:
        return "unknown"
    return "update_available"


def governing_review(reviews: list[dict], integration: str, pinned: str | None) -> dict | None:
    """The review a package's status comes from (``reviews`` newest first).

    The newest pull request for this package alone, while the pinned version
    is still below that PR's target (so it is not merged yet); otherwise the
    newest review covering it. See the module docstring for why.
    """
    covering = [r for r in reviews if integration in covered(r)]
    for record in covering:
        if record.get("kind") != "pull_request" or set(covered(record)) != {integration}:
            continue
        target = covered(record).get(integration)
        if pinned is None or target is None or not is_at_least(pinned, target):
            return record
        break  # the newest PR is merged (the pin reached it): older PRs are history
    return covering[0] if covering else None


def _load_entry(repository: str, subscribers_path: Path) -> dict:
    """The repository's subscriber entry; 404 if it isn't connected."""
    try:
        data = json.loads(subscribers_path.read_text(encoding="utf-8"))
        entries = data["subscribers"]
    except FileNotFoundError as error:
        raise HTTPException(404, "Repository not connected") from error
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise HTTPException(503, "The subscriber list is unavailable") from error
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and str(entry.get("repository", "")).lower() == repository.lower():
            return entry
    raise HTTPException(404, "Repository not connected")


def _repository_name(owner: str, name: str) -> str:
    if not NAME_PATTERN.match(owner) or not NAME_PATTERN.match(name):
        raise HTTPException(400, "Invalid repository name")
    return f"{owner}/{name}"


def _reviews(repository: str, reports_path: Path) -> list[dict]:
    """The repository's review records, newest first."""
    records = [r for r in read_report_records(reports_path) if r["repository"].lower() == repository.lower()]
    return sorted(records, key=lambda record: record["reported_at"], reverse=True)


def read_repository(owner: str, name: str, *, subscribers_path: Path | None = None,
                    reports_path: Path | None = None, sources_path: Path | None = None,
                    lookup: LatestLookup = latest_version) -> dict:
    repository = _repository_name(owner, name)
    subscribers_path = subscribers_path or config.SUBSCRIBERS_PATH
    reports_path = reports_path or config.SUBSCRIPTION_REPORTS_PATH
    entry = _load_entry(repository, subscribers_path)
    repository = entry["repository"]  # GitHub's spelling
    reviews = _reviews(repository, reports_path)
    review = review_state(reports_path.parent, repository)
    packages_by_integration = {p["integration"]: p for p in supported_packages(sources_path)}

    integrations = [n for n in entry.get("integrations", []) if isinstance(n, str)]
    versions = entry.get("versions") if isinstance(entry.get("versions"), dict) else {}
    assumed = set(entry.get("assumed") or [])
    known = {n: packages_by_integration[n] for n in integrations if n in packages_by_integration}
    latest = latest_versions(((p["ecosystem"], p["name"]) for p in known.values()), lookup)

    rows = []
    for integration in integrations:
        package = known.get(integration)
        pinned = versions.get(integration) if isinstance(versions.get(integration), str) else None
        newest = latest.get((package["ecosystem"], package["name"])) if package else None
        last = governing_review(reviews, integration, pinned)
        rows.append({
            "integration": integration,
            "ecosystem": package["ecosystem"] if package else None,
            "package": package["name"] if package else integration,
            "upstream": package["repository"] if package else None,
            "pinned": pinned,
            # Not pinned in the repository: assumed to be the latest when it connected.
            "assumed": integration in assumed,
            "latest": newest,
            "status": package_status(pinned, newest, last, covered(last).get(integration) if last else None,
                                     review["state"] == "reviewing"),
            "review": None if last is None else {
                key: last.get(key) for key in ("id", "kind", "issue_url", "reported_at", "verdict")
            },
        })
    return {
        "repository": repository,
        "url": f"https://github.com/{repository}",
        "since": entry.get("since"),
        "app_connected": isinstance(entry.get("installation_id"), int),
        "review": review,
        "packages": rows,
        "reviews": [summary(record) for record in reviews[:REVIEWS_SHOWN]],
    }


def read_review(owner: str, name: str, review: str, *, subscribers_path: Path | None = None,
                reports_path: Path | None = None) -> dict:
    """One review in full: the report and the proposed change (404 if there's no such review)."""
    repository = _repository_name(owner, name)
    if not REVIEW_ID_PATTERN.match(review):
        raise HTTPException(404, "Review not found")
    entry = _load_entry(repository, subscribers_path or config.SUBSCRIBERS_PATH)
    for record in _reviews(entry["repository"], reports_path or config.SUBSCRIPTION_REPORTS_PATH):
        if record["id"] == review:
            diff = record.get("diff")
            return {
                **summary(record),
                "report": record.get("report") if isinstance(record.get("report"), str) else None,
                "diff": [item for item in diff if isinstance(item, dict)] if isinstance(diff, list) else [],
                "commit": record.get("commit"),
                "tool_calls": record.get("tool_calls") if isinstance(record.get("tool_calls"), dict) else {},
            }
    raise HTTPException(404, "Review not found")
