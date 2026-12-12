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
from dataclasses import dataclass, field
from pathlib import Path

from bridgewatch_monitor.github import GitHubError
from bridgewatch_monitor.github_app import GitHubApp
from bridgewatch_monitor.models import Source
from bridgewatch_monitor.subscribe import (
    discover,
    subscribe,
    subscribed_repositories,
    unsubscribe,
    unsubscribe_installation,
)

logger = logging.getLogger(__name__)

SUBSCRIBED_BY = "the BridgeWatch GitHub App"


def sync_repository(app: GitHubApp, installation_id: int, repository: str, sources: list[Source], path: Path) -> str:
    """Read one covered repository's dependencies and subscribe, update or drop it; describe what happened.

    Used for a new installation, repositories added to one, a push that
    touched a dependency file, and by ``app-sync``. The same call is right
    in every case because the outcome depends only on what the repository
    declares *now*: subscribing twice is an update, and a repository that
    stopped using every monitored package is removed.

    Raises:
        GitHubError: The token couldn't be minted or a file couldn't be read.
    """
    with app.client_for(installation_id, repository) as github:
        discovery = discover(repository, sources, github)
    if not discovery.integrations:
        removed = unsubscribe(repository, sources, path=path)
        found = f"{len(discovery.dependencies)} packages in {len(discovery.files)} dependency files"
        if removed:
            return f"{repository}: no monitored package any more ({found}); unsubscribed"
        return f"{repository}: no monitored package ({found}); not subscribed"
    entry = subscribe(
        discovery, sources, delivery="hosted", path=path, installation_id=installation_id, subscribed_by=SUBSCRIBED_BY
    )
    pins = ", ".join(f"{name} {version}" for name, version in entry.get("versions", {}).items())
    return f"{repository}: subscribed to {', '.join(entry['integrations'])}" + (f" (pinned {pins})" if pins else "")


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
