"""Tell subscribed repositories about new upstream changes (``bridgewatch-monitor notify``).

For each live change event a subscribed repository cares about, deliver the
change event envelope (``contracts/change_event.v1.schema.json``) in one of
two ways, chosen per subscriber with ``"delivery"``:

- ``"dispatch"`` (the default): send the repository a GitHub
  ``repository_dispatch`` with event type ``bridgewatch-upstream-change`` and
  the envelope as its ``client_payload``. A workflow in that repository
  listening for the event (BridgeWatch's GitHub Action) then starts on the
  repository's latest commit and reads the envelope as
  ``github.event.client_payload``. The repository runs the analysis itself.
- ``"hosted"``: write ``{"repository": ..., "envelope": ...}`` to the data
  folder's ``outbox/``. BridgeWatch's own analysis worker
  (``bridgewatch-agent-analyze --outbox``) picks it up, analyzes the
  repository and reports back. This is the outbox pattern: the monitor never
  calls the worker directly, and in the cloud the folder becomes a queue
  (e.g. Pub/Sub) carrying the same message.

Who is subscribed, and to what, is ``subscribers.json`` in the data folder
(``monitor/data/``, gitignored, like the other runtime state; the format is in
``monitor/subscribers.example.json``): a stand-in
for what a GitHub App installation would record automatically (which
repositories installed BridgeWatch and which integrations their dependency
files use). Everything else here would stay the same with an App, except
where the token comes from.

Rules for what is sent:

- Only live events (``origin == "check"``). Backfilled history never starts
  work, as in the envelope contract.
- Only events detected at or after the subscriber's ``since``, so subscribing
  does not replay every past change.
- Only once manifest has processed the event, so the envelope carries its
  evidence documents. Streams without document rules ("watch only") are
  never processed by manifest and are sent at once.
- Not to a repository already on the released version or newer, when its
  subscription records an exact pin (``"versions"``, written by
  ``subscribe``). Only releases carry a version; commits are never skipped.
- Each (event, repository) pair once. Deliveries are recorded in
  ``notified.txt`` as they happen; a failed one is not recorded, so the next
  run tries it again. Dispatches are not retried within a run, because each
  accepted request starts a workflow run.

Dispatches need ``BRIDGEWATCH_DISPATCH_TOKEN``, a token with write access to the
subscribed repositories' contents; hosted delivery needs no token. It is deliberately separate from
``GITHUB_TOKEN``: polling public repositories needs only read access, so the
token every monitoring command uses never holds write access.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

from bridgewatch_monitor.envelope import EnvelopeError, build_envelope
from bridgewatch_monitor.github import GitHubClient, GitHubError, RateLimitExceeded
from bridgewatch_monitor.models import ChangeEvent, Source
from bridgewatch_monitor.store import Store

EVENT_TYPE = "bridgewatch-upstream-change"
TOKEN_VARIABLE = "BRIDGEWATCH_DISPATCH_TOKEN"

# The format, with BridgeWatch's own subscription, checked into the repository.
# Live subscriptions are runtime data in the data folder (Store.subscribers_path).
EXAMPLE_SUBSCRIBERS_PATH = Path(__file__).resolve().parents[2] / "subscribers.example.json"

# GitHub names: the owner starts with a letter or digit (letters, digits, '-');
# the repository may use '.', but is never '.' or '..' (a path segment).
REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/(?!\.\.?$)[A-Za-z0-9_.-]+$")
SUBSCRIBER_KEYS = {"repository", "integrations", "since", "delivery", "versions", "assumed", "notes", "installation_id"}
DELIVERIES = ("dispatch", "hosted")


class SubscriberError(ValueError):
    """Raised when ``subscribers.json`` is malformed or inconsistent."""


@dataclass(frozen=True)
class Subscriber:
    """One repository that wants to hear about changes to some integrations.

    Attributes:
        repository: ``owner/name`` on GitHub, where the dispatch is sent.
        integrations: Integration names from ``sources.json`` (e.g. ``openai``).
        since: Only events detected at or after this time
            (``YYYY-MM-DDTHH:MM:SSZ``) are sent.
        delivery: ``"dispatch"`` (the repository's workflow analyzes) or
            ``"hosted"`` (BridgeWatch's worker analyzes, via the outbox).
        notes: Free text for people; ignored by the code.
        versions: The exact version the repository pins, per integration,
            e.g. ``{"openai": "3.36.0"}``. A release at or below it is
            skipped. Absent when unknown (unpinned), so nothing is skipped.
        installation_id: The BridgeWatch GitHub App installation that covers
            the repository, when it was subscribed through the App (webhook
            or ``app-sync``). The worker mints its tokens from it. ``None``
            for repositories subscribed by hand, which use a personal token.
    """

    repository: str
    integrations: tuple[str, ...]
    since: str
    notes: str | None = None
    delivery: str = "dispatch"
    versions: dict[str, str] = field(default_factory=dict)
    installation_id: int | None = None


@dataclass(frozen=True)
class Notification:
    """One event to deliver to one repository, by ``delivery``."""

    event: ChangeEvent
    repository: str
    delivery: str = "dispatch"


@dataclass(frozen=True)
class NotifyResult:
    """The outcome of one notification. ``error`` is ``None`` when it was sent."""

    notification: Notification
    error: str | None = None


@dataclass
class NotifySummary:
    """What one ``notify`` run did.

    Attributes:
        results: One per notification attempted, in sending order.
        waiting: Events held back until manifest has processed them.
        up_to_date: Deliveries skipped because the repository already pins
            the released version or newer.
        dry_run: Nothing was sent or recorded.
        rate_limited: GitHub's rate limit stopped the run; the rest are
            still pending.
        reset_at: When the rate limit resets, if GitHub said.
    """

    results: list[NotifyResult] = field(default_factory=list)
    waiting: int = 0
    up_to_date: int = 0
    dry_run: bool = False
    rate_limited: bool = False
    reset_at: str | None = None

    @property
    def sent(self) -> int:
        return sum(1 for result in self.results if result.error is None)

    @property
    def failed(self) -> int:
        return sum(1 for result in self.results if result.error is not None)


def load_subscribers(sources: list[Source], path: Path) -> list[Subscriber]:
    """Read and validate ``subscribers.json``; a missing file means no subscribers yet.

    Validation is strict, like ``sources.json``: an unknown key, a misspelled
    integration or a malformed date is rejected with the entry's position,
    rather than silently never sending anything.

    Args:
        sources: The registry, to check integration names against.
        path: The file to read.

    Raises:
        SubscriberError: The file is not JSON, or an entry is invalid.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except json.JSONDecodeError as error:
        raise SubscriberError(f"{path} is not valid JSON ({error})") from None
    if not isinstance(data, dict) or set(data) != {"subscribers"} or not isinstance(data["subscribers"], list):
        raise SubscriberError(f'{path} must be an object with one key, "subscribers", holding a list')

    known = {source.integration for source in sources}
    subscribers = []
    seen = set()
    for index, entry in enumerate(data["subscribers"]):
        where = f"{path.name}: subscribers[{index}]"
        subscriber = _parse_subscriber(entry, where, known)
        if subscriber.repository in seen:
            raise SubscriberError(f"{where}: {subscriber.repository} is listed twice")
        seen.add(subscriber.repository)
        subscribers.append(subscriber)
    return subscribers


def pending_notifications(
    sources: list[Source], subscribers: list[Subscriber], store: Store
) -> tuple[list[Notification], int, int]:
    """Work out what to send. Reads the data folder; sends and writes nothing.

    Returns:
        The notifications to send, oldest detection first; the number of
        events held back because manifest has not processed them yet; and
        the number of deliveries skipped because the repository is already
        on the released version or newer.
    """
    events = [event for event in store.load_events() if event.origin == "check"]
    events.sort(key=lambda event: (event.detected_at, event.event_id))
    done = store.load_notified()
    progress = store.load_manifest_state().streams
    with_documents = {
        source.stream_key(stream) for source in sources for stream in source.streams if stream.documents
    }

    notifications = []
    waiting = set()
    up_to_date = 0
    # Evidence-only sources (API specs) are ingested for the agent to search,
    # but never trigger an analysis themselves.
    silent = {source.id for source in sources if not source.notify}
    for event in events:
        # Pre-releases (alphas, betas, release candidates) are not what a
        # repository should upgrade to, so nobody gets an issue about one.
        if event.source_id in silent or event.prerelease:
            continue
        interested = [
            subscriber
            for subscriber in subscribers
            if event.integration in subscriber.integrations
            and event.detected_at >= subscriber.since
            and (event.event_id, subscriber.repository) not in done
        ]
        current = [subscriber for subscriber in interested if _already_current(event, subscriber)]
        up_to_date += len(current)
        interested = [subscriber for subscriber in interested if subscriber not in current]
        if not interested:
            continue
        if event.stream_key in with_documents and not _manifest_processed(event, progress.get(event.stream_key)):
            waiting.add(event.event_id)
            continue
        notifications.extend(
            Notification(event, subscriber.repository, subscriber.delivery) for subscriber in interested
        )
    return notifications, len(waiting), up_to_date


def run_notify(
    sources: list[Source],
    subscribers: list[Subscriber],
    store: Store,
    github: GitHubClient | None,
    *,
    dry_run: bool = False,
) -> NotifySummary:
    """Deliver every pending notification and record each one that was accepted.

    Hosted deliveries are written to the outbox; dispatches are sent to
    GitHub. Either way the delivery is recorded in ``notified.txt`` right
    after it succeeds.

    Args:
        sources, subscribers, store: As for ``pending_notifications``.
        github: A client authenticated with the dispatch token; may be
            ``None`` for a dry run or when every subscriber is hosted.
        dry_run: Build every envelope, but send, write and record nothing.
    """
    notifications, waiting, up_to_date = pending_notifications(sources, subscribers, store)
    summary = NotifySummary(waiting=waiting, dry_run=dry_run, up_to_date=up_to_date)
    for notification in notifications:
        event = notification.event
        try:
            envelope = build_envelope(event.event_id, store)
        except EnvelopeError as error:
            summary.results.append(NotifyResult(notification, str(error)))
            continue
        if dry_run:
            summary.results.append(NotifyResult(notification))
            continue
        if notification.delivery == "hosted":
            store.write_outbox(notification.repository, envelope)
            store.append_notified(event.event_id, notification.repository)
            summary.results.append(NotifyResult(notification))
            continue
        if github is None:
            raise ValueError("a GitHub client is required unless dry_run is set")
        try:
            github.dispatch(notification.repository, EVENT_TYPE, envelope)
        except RateLimitExceeded as error:
            summary.rate_limited, summary.reset_at = True, error.reset_at
            break
        except GitHubError as error:
            summary.results.append(NotifyResult(notification, str(error)))
            continue
        store.append_notified(event.event_id, notification.repository)
        summary.results.append(NotifyResult(notification))
    return summary


class ReplayError(ValueError):
    """Raised when ``replay`` can't find the event or the repository."""


def replay(
    subscribers: list[Subscriber],
    store: Store,
    repository: str,
    *,
    event_id: str | None = None,
    source_id: str | None = None,
) -> ChangeEvent:
    """Deliver one already-detected release to one repository again, on demand.

    For demos and testing: a real upstream release can't be scheduled, so
    this re-sends one that already happened, ignoring the rules that would
    normally skip it (the repository's ``since`` date, an earlier delivery,
    a pin that is already current). It writes the same envelope ``notify``
    would to the outbox, so the hosted worker's next run analyzes it.

    Exactly one of ``event_id`` (a full id or a unique prefix of one) and
    ``source_id`` (meaning: that source's newest non-pre-release event)
    picks the event. Its documents must already be ingested, as for any
    delivery: the envelope cites them.

    Raises:
        ReplayError: The repository isn't subscribed (hosted), or no single
            event matches.
        EnvelopeError: The event's documents haven't been processed yet.
    """
    subscriber = next((s for s in subscribers if s.repository == repository), None)
    if subscriber is None or subscriber.delivery != "hosted":
        raise ReplayError(f"{repository} is not a hosted subscriber in subscribers.json")
    if (event_id is None) == (source_id is None):
        raise ReplayError("give exactly one of an event id or a source id")

    # Only live detections: backfilled history is never analyzed (the worker
    # refuses it), and a new source's first check records no events at all.
    events = [event for event in store.load_events() if event.origin == "check"]
    if event_id is not None:
        matches = [event for event in events if event.event_id.startswith(event_id)]
        if len(matches) != 1:
            raise ReplayError(f"{len(matches)} events match {event_id!r}; give more of the id")
        event = matches[0]
    else:
        releases = [e for e in events if e.source_id == source_id and e.stream == "releases" and not e.prerelease]
        if not releases:
            raise ReplayError(f"no live releases recorded yet for source {source_id!r}")
        event = max(releases, key=lambda e: (e.occurred_at, e.event_id))

    envelope = build_envelope(event.event_id, store)
    store.write_outbox(repository, envelope)
    store.append_notified(event.event_id, repository)
    return event


# -- helpers -----------------------------------------------------------------


def _already_current(event: ChangeEvent, subscriber: Subscriber) -> bool:
    """True if ``subscriber`` already pins this release's version or a newer one.

    Only releases have a version (their tag, e.g. ``v3.60.0``); a commit, or
    a tag or pin that isn't a version, is never treated as current.
    """
    pinned = subscriber.versions.get(event.integration)
    if event.stream != "releases" or pinned is None:
        return False
    try:
        return Version(release_version(event.ref)) <= Version(pinned)
    except InvalidVersion:
        return False


def release_version(tag: str) -> str:
    """Return the version part of a release tag: everything from its first digit.

    ``v3.60.0`` -> ``3.60.0``; ``sdk-v1.20.0`` (a monorepo prefix) ->
    ``1.20.0``; ``3.1.3`` stays as it is. A tag without digits is returned
    unchanged, and then fails version parsing like any non-version tag.
    """
    match = re.search(r"\d", tag)
    return tag[match.start():] if match else tag


def _manifest_processed(event: ChangeEvent, progress: Any) -> bool:
    """True if manifest's progress on the event's stream has reached the event.

    Manifest works through a stream in ``(occurred_at, event_id)`` order and
    records the last event it completed, so everything up to that point has
    been processed (including events it skipped as unchanged).
    """
    if progress is None:
        return False
    return (event.occurred_at, event.event_id) <= (progress.last_event_at, progress.last_event_id)


def _parse_subscriber(entry: Any, where: str, known_integrations: set[str]) -> Subscriber:
    if not isinstance(entry, dict):
        raise SubscriberError(f"{where} must be an object")
    unknown = set(entry) - SUBSCRIBER_KEYS
    if unknown:
        raise SubscriberError(f"{where}: unknown key(s) {', '.join(sorted(unknown))}")

    repository = entry.get("repository")
    if not isinstance(repository, str) or not REPOSITORY_PATTERN.match(repository):
        raise SubscriberError(f'{where}: "repository" must be "owner/name"')

    integrations = entry.get("integrations")
    if not isinstance(integrations, list) or not integrations or not all(isinstance(i, str) for i in integrations):
        raise SubscriberError(f'{where}: "integrations" must be a non-empty list of names')
    missing = sorted(set(integrations) - known_integrations)
    if missing:
        raise SubscriberError(
            f"{where}: unknown integration(s) {', '.join(missing)}; "
            f"sources.json has {', '.join(sorted(known_integrations))}"
        )

    since = entry.get("since")
    if not isinstance(since, str):
        raise SubscriberError(f'{where}: "since" must be a time like 2026-11-30T00:00:00Z')
    try:
        moment = datetime.strptime(since, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    except ValueError:
        raise SubscriberError(f'{where}: "since" must be a time like 2026-11-30T00:00:00Z, not {since!r}') from None

    notes = entry.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise SubscriberError(f'{where}: "notes" must be text')

    delivery = entry.get("delivery", "dispatch")
    if delivery not in DELIVERIES:
        raise SubscriberError(f'{where}: "delivery" must be one of {", ".join(DELIVERIES)}, not {delivery!r}')

    versions = entry.get("versions", {})
    if not isinstance(versions, dict) or not all(
        isinstance(name, str) and isinstance(version, str) for name, version in versions.items()
    ):
        raise SubscriberError(f'{where}: "versions" must map integration names to version strings')
    unknown_versions = sorted(set(versions) - set(integrations))
    if unknown_versions:
        raise SubscriberError(f'{where}: "versions" names integrations not subscribed to: {", ".join(unknown_versions)}')

    # Integrations whose version in "versions" is assumed (latest when the
    # repository connected), not read from a pin or lock file. Shown as such.
    assumed = entry.get("assumed", [])
    if not isinstance(assumed, list) or not all(isinstance(name, str) and name in versions for name in assumed):
        raise SubscriberError(f'{where}: "assumed" must list integrations that have a version in "versions"')

    installation_id = entry.get("installation_id")
    # bool is a subclass of int in Python, so `true` would otherwise pass as 1.
    if installation_id is not None and (
        not isinstance(installation_id, int) or isinstance(installation_id, bool) or installation_id <= 0
    ):
        raise SubscriberError(f'{where}: "installation_id" must be a positive whole number')
    return Subscriber(
        repository,
        tuple(integrations),
        moment.strftime("%Y-%m-%dT%H:%M:%SZ"),
        notes,
        delivery,
        dict(versions),
        installation_id,
    )
