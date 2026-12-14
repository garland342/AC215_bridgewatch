"""Keep ``subscribers.json`` in step with the BridgeWatch GitHub App's installations.

Installing the App *is* subscribing: the owner consents and picks the
repositories, and BridgeWatch reads each one's dependency files to decide
what it should hear about. This module holds that logic. Two callers use it:

- ``webhook.py``, as events arrive (install, repositories added or removed,
  uninstall, pushes that change dependency files, renames);
- ``bridgewatch-monitor app-sync``, which compares the whole file with
  GitHub's list of installations and repairs any difference. Webhooks can be
  missed (the laptop was off, the server crashed mid-event), so the sync is
  the safety net.

Rules, as agreed for the first version:

- An App subscription is ``"delivery": "hosted"``, subscribed from the moment
  it is first seen (no backlog of past releases), and records the
  installation id so the worker can mint tokens from it.
- A repository that declares no monitored package is not subscribed. It is
  reported, not an error. If a later push adds such a package, the push
  handler subscribes it then.
- Entries without an ``installation_id`` were subscribed by hand. Sync never
  removes them, because the App may simply not be installed there yet. If
  the App does cover one, the entry is converted to an App subscription and
  keeps its ``since``.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from packaging.version import InvalidVersion, Version

from bridgewatch_monitor import onboarding_job
from bridgewatch_monitor.github import GitHubError
from bridgewatch_monitor.github_app import GitHubApp
from bridgewatch_monitor.models import Source
from bridgewatch_monitor.registries import LatestLookup, latest_version
from bridgewatch_monitor.store import Store
from bridgewatch_monitor.subscribe import (
    Discovery,
    discover,
    subscribe,
    subscribed_integrations,
    subscribed_repositories,
    unsubscribe,
    unsubscribe_installation,
)

logger = logging.getLogger(__name__)

SUBSCRIBED_BY = "the Bridgewatch GitHub App"
# On-demand reviews (a `/bridgewatch review` comment, the dashboard's button)
# run the agent, which costs money, and the dashboard is public: at most one
# per repository in this window, counting the review queued when it connected.
REVIEW_COOLDOWN_SECONDS = 1_800


def onboarding_packages(
    entry: dict, discovery: Discovery, sources: list[Source], latest: LatestLookup
) -> list[dict]:
    """The watched packages a repository is behind on: its version, the latest, where the code lives.

    An assumed version was the latest when the repository connected, so it
    counts only once a newer release exists. A package whose version is
    unknown or whose latest release can't be read is left out.
    """
    by_integration = {source.integration: source for source in sources if source.notify}
    behind = []
    for integration, version in sorted(entry.get("versions", {}).items()):
        source = by_integration.get(integration)
        found = discovery.integrations.get(integration)
        if source is None or not found:
            continue
        newest = latest(found[0].ecosystem, found[0].name)
        try:
            if not newest or Version(newest) <= Version(version):
                continue
        except InvalidVersion:
            continue
        stream = next((s for s in source.streams if s.type == "releases"), None)
        behind.append({
            "integration": integration,
            "ecosystem": found[0].ecosystem,
            "package": found[0].name,
            "version": version,
            "latest": newest,
            "upstream": source.repository,
            "tag_prefix": stream.tag_prefix if stream else None,
        })
    return behind


def sync_repository(
    app: GitHubApp,
    installation_id: int,
    repository: str,
    sources: list[Source],
    path: Path,
    *,
    latest: LatestLookup | None = None,
    review_added: bool = False,
) -> str:
    """Read one covered repository's dependencies and subscribe, update or drop it; describe what happened.

    Used for a new installation, repositories added to one, a push that
    touched a dependency file, and by ``app-sync``. The same call is right
    in every case because the outcome depends only on what the repository
    declares *now*: subscribing twice is an update, and a repository that
    stopped using every monitored package is removed.

    A repository subscribed for the first time also gets an *onboarding*
    analysis queued in the outbox: one agent run over every watched package
    it is behind on, so it hears about what already changed instead of only
    about releases after today.

    With ``review_added`` (the push handler), a repository that was already
    subscribed and now declares a watched package it didn't before gets a
    review of each such package it is behind on, e.g. ``stripe==14.4.1``
    added while 17.1.0 is out. Without it, the package would only be
    reviewed at its next release. Only the push handler asks: the same
    difference also appears when Bridgewatch starts watching a new package
    (a new entry in ``sources.json``), and that shouldn't start a paid
    review in every repository that uses it.

    Raises:
        GitHubError: The token couldn't be minted or a file couldn't be read.
    """
    # Looked up at call time (not as a default argument) so tests can replace it.
    latest = latest or latest_version
    with app.client_for(installation_id, repository) as github:
        discovery = discover(repository, sources, github, latest=latest)
    # What the repository watched before this change (None: not subscribed).
    before = subscribed_integrations(path, repository)
    if not discovery.integrations:
        removed = unsubscribe(repository, sources, path=path)
        found = f"{len(discovery.dependencies)} packages in {len(discovery.files)} dependency files"
        if removed:
            return f"{repository}: no monitored package any more ({found}); unsubscribed"
        return f"{repository}: no monitored package ({found}); not subscribed"
    entry = subscribe(
        discovery, sources, delivery="hosted", path=path, installation_id=installation_id, subscribed_by=SUBSCRIBED_BY
    )
    assumed = set(entry.get("assumed", []))
    pins = ", ".join(
        f"{name} {'~' if name in assumed else ''}{version}" for name, version in entry.get("versions", {}).items()
    )
    summary = f"{repository}: subscribed to {', '.join(entry['integrations'])}" + (f" (versions {pins})" if pins else "")
    if before is None:
        queued = _queue_review(repository, entry, discovery, sources, path, latest)
        if queued:
            summary += f"; review started: {queued}"
    elif review_added:
        added = set(entry["integrations"]) - before
        queued = _queue_added_reviews(repository, entry, discovery, sources, path, latest, added) if added else None
        if queued:
            summary += f"; added-package review started: {queued}"
    return summary


def _queue_review(
    repository: str, entry: dict, discovery: Discovery, sources: list[Source], path: Path, latest: LatestLookup
) -> str | None:
    """Queue one review of every package the repository is behind on, and start it; describe it.

    Returns ``None`` when no package is behind (nothing to review).
    """
    behind = onboarding_packages(entry, discovery, sources, latest)
    if not behind:
        return None
    Store(path.parent).write_onboarding(repository, {"packages": behind})
    names = ", ".join(f"{p['integration']} {p['version']} → {p['latest']}" for p in behind)
    # In the cluster, start the review now instead of at the next hourly run.
    job = onboarding_job.launch_onboarding(repository)
    if job:
        logger.info("%s: review job %s started", repository, job)
    return names if job else f"{names} (at the next hourly run)"


def _queue_added_reviews(
    repository: str,
    entry: dict,
    discovery: Discovery,
    sources: list[Source],
    path: Path,
    latest: LatestLookup,
    added: set[str],
) -> str | None:
    """Queue a review of each newly added package the repository is behind on, and start them; describe it.

    One message per package (``Store.write_onboarding`` with ``key``), so each
    gets its own pull request on the package's branch (``bridgewatch/stripe``),
    the branch its later releases update too. The repository's open full
    review (``bridgewatch/upgrades``) is left alone. One Job reviews them
    all: it handles every queued onboarding message of the repository.

    Returns ``None`` when no added package is behind: one added at its
    latest version, or without a known version, needs no review.
    """
    behind = [p for p in onboarding_packages(entry, discovery, sources, latest) if p["integration"] in added]
    if not behind:
        return None
    store = Store(path.parent)
    for package in behind:
        store.write_onboarding(repository, {"packages": [package], "key": package["integration"]},
                               key=package["integration"])
    names = ", ".join(f"{p['integration']} {p['version']} → {p['latest']}" for p in behind)
    job = onboarding_job.launch_onboarding(repository)
    if job:
        logger.info("%s: review job %s started for added packages", repository, job)
    return names if job else f"{names} (at the next hourly run)"


@dataclass
class ReviewResult:
    """The outcome of an on-demand review request, for a reply comment or the dashboard."""

    started: bool
    message: str


def request_review(
    app: GitHubApp,
    repository: str,
    sources: list[Source],
    path: Path,
    *,
    latest: LatestLookup | None = None,
    now: Callable[[], float] = time.time,
) -> ReviewResult:
    """Review a connected repository now: every watched package it is behind on, in one agent run.

    The same review a repository gets when it first connects (see
    ``sync_repository``), on request. Its dependency files are read again
    first, so the review sees today's versions, and the result updates the
    repository's existing upgrade-review issue rather than opening another.

    Refused (``started=False``, with the reason) for a repository not
    connected through the App, within ``REVIEW_COOLDOWN_SECONDS`` of the
    last review, or with nothing behind.

    Raises:
        GitHubError: The repository couldn't be read.
    """
    connected = {name.lower(): (name, installation) for name, installation in subscribed_repositories(path).items()}
    found = connected.get(repository.lower())
    if found is None:
        return ReviewResult(False, "Not connected to Bridgewatch.")
    repository, installation_id = found
    if installation_id is None:
        return ReviewResult(False, "Install the Bridgewatch GitHub App on this repository first.")
    last = Store(path.parent).last_review_request(repository)
    if last is not None and now() - last < REVIEW_COOLDOWN_SECONDS:
        wait = max(1, round((REVIEW_COOLDOWN_SECONDS - (now() - last)) / 60))
        return ReviewResult(False, f"Reviewed recently; available again in {wait} min.")

    latest = latest or latest_version
    with app.client_for(installation_id, repository) as github:
        discovery = discover(repository, sources, github, latest=latest)
    if not discovery.integrations:
        unsubscribe(repository, sources, path=path)
        return ReviewResult(False, "No watched packages any more; unsubscribed.")
    entry = subscribe(
        discovery, sources, delivery="hosted", path=path, installation_id=installation_id, subscribed_by=SUBSCRIBED_BY
    )
    queued = _queue_review(repository, entry, discovery, sources, path, latest)
    if queued is None:
        return ReviewResult(False, "Up to date: nothing to review.")
    return ReviewResult(True, f"Review started: {queued}.")


def remove_repositories(repositories: list[str], sources: list[Source], path: Path) -> list[str]:
    """Unsubscribe repositories the App can no longer see; describe each one that was subscribed."""
    return [f"{repository}: unsubscribed" for repository in repositories if unsubscribe(repository, sources, path=path)]


def remove_installation(installation_id: int, sources: list[Source], path: Path) -> list[str]:
    """Unsubscribe everything recorded for an installation that was deleted."""
    removed = unsubscribe_installation(installation_id, sources, path=path)
    return [f"{repository}: unsubscribed (App uninstalled)" for repository in removed]


@dataclass
class SyncSummary:
    """What one ``app-sync`` run did.

    Attributes:
        changes: One line per repository looked at (subscribed, updated,
            skipped or removed).
        errors: One line per repository or installation that couldn't be
            processed; the rest of the run continues.
        manual: Subscriptions made by hand that the App doesn't cover. Left
            untouched and listed so it's clear they still rely on a token.
    """

    changes: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    manual: list[str] = field(default_factory=list)


def sync_installations(app: GitHubApp, sources: list[Source], path: Path) -> SyncSummary:
    """Make ``subscribers.json`` match the App's actual installations.

    1. Ask GitHub for every installation and the repositories each covers.
    2. Discover every covered repository again (subscribe, update or skip).
    3. Remove App subscriptions whose repository is no longer covered.

    Suspended installations are left exactly as they are: the owner paused
    the App, which isn't the same as removing it, and no token can be minted
    for them anyway.

    An installation whose repositories can't be listed is reported and its
    subscriptions are kept: a GitHub outage must never look like "uninstalled
    everywhere" and wipe the file.

    Raises:
        GitHubError: The installations themselves couldn't be listed (the
            App's credentials or GitHub); nothing was changed.
    """
    summary = SyncSummary()
    covered: dict[str, int] = {}  # lower-cased repository -> installation
    names: dict[str, str] = {}  # lower-cased -> as GitHub spells it
    keep: set[int] = set()  # installations whose entries must not be removed
    for installation in app.installations():
        if installation.suspended:
            keep.add(installation.id)
            summary.changes.append(f"installation {installation.id} ({installation.account}): suspended; left as is")
            continue
        try:
            repositories = app.installation_repositories(installation.id)
        except GitHubError as error:
            keep.add(installation.id)
            summary.errors.append(f"installation {installation.id} ({installation.account}): {error}")
            continue
        for repository in repositories:
            covered[repository.lower()] = installation.id
            names[repository.lower()] = repository

    for key, installation_id in sorted(covered.items()):
        try:
            summary.changes.append(sync_repository(app, installation_id, names[key], sources, path))
        except GitHubError as error:
            summary.errors.append(f"{names[key]}: {error}")

    for repository, installation_id in sorted(subscribed_repositories(path).items()):
        if repository.lower() in covered:
            continue
        if installation_id is None:
            summary.manual.append(repository)
        elif installation_id not in keep:
            summary.changes.extend(remove_repositories([repository], sources, path))
    return summary
