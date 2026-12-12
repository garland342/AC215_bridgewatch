"""The ``backfill`` command: record each stream's past changes.

``check`` only sees what changes from now on. ``backfill`` reads a stream's
history from GitHub (all of it, or back to ``--since``) and appends every
past commit or release to ``events.jsonl`` as a ``ChangeEvent`` with
``origin="backfill"``. That history is the training data for the scheduling
model, and lets ``fetch`` download past versions.

How it fits with ``check``:

- Events are built by ``check.make_event``, so a change gets the same
  ``event_id`` whichever command records it. Anything already in
  ``events.jsonl`` is skipped, which makes backfill safe to rerun at any
  time, e.g. to fill a gap that ``check`` reported.
- It never touches ``state.json`` (that is ``check``'s memory of where it
  left off) and writes nothing to ``polls.jsonl`` (which measures what
  *scheduled* checking costs; history requests would distort it).
- Backfilled events are appended after events ``check`` already recorded, so
  ``events.jsonl`` is no longer in time order. Readers sort by
  ``occurred_at``.
- Their ``detected_at`` is when backfill recorded them, so it says nothing
  about detection delay. Delay measurements keep only ``origin == "check"``.

Don't start a backfill at the top of the hour, when the scheduled ``check``
runs: if both record the same brand-new change at the same moment, it can be
appended twice. Runs on the same data folder are not coordinated.
"""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from bridgewatch_monitor.check import make_event, select_streams
from bridgewatch_monitor.github import GitHubClient, GitHubError, RateLimitExceeded
from bridgewatch_monitor.models import ChangeEvent, Source, Stream, utc_now
from bridgewatch_monitor.store import Store

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StreamBackfill:
    """The outcome of backfilling one stream.

    Attributes:
        stream_key: Which stream.
        found: How many commits/releases its history has (within ``since``).
        events: The ones not recorded before, oldest first. Only these are
            appended.
        complete: ``False`` if GitHub's history was cut off at the page cap,
            so older changes are missing.
        error: What went wrong, if the stream couldn't be read; otherwise
            ``None``.
        rate_limited: ``True`` if the rate limit stopped this stream;
            ``run_backfill`` then stops the run.
        reset_at: When the rate limit resets, if known.
    """

    stream_key: str
    found: int
    events: tuple[ChangeEvent, ...]
    complete: bool
    error: str | None = None
    rate_limited: bool = False
    reset_at: str | None = None


@dataclass(frozen=True)
class BackfillSummary:
    """What one ``run_backfill`` did, for the command line to report."""

    results: tuple[StreamBackfill, ...]
    new_events: int
    errors: int
    rate_limited: bool
    reset_at: str | None


def backfill_stream(
    source: Source,
    stream: Stream,
    github: GitHubClient,
    *,
    since: str | None = None,
    known_event_ids: set[str] | frozenset[str] = frozenset(),
    recorded_at: str | None = None,
) -> StreamBackfill:
    """Read one stream's history and return the events not recorded yet.

    Writes nothing; ``run_backfill`` saves the results.

    Args:
        source, stream: What to backfill, from the registry.
        github: The client used to read history.
        since: ISO 8601 UTC time; older changes are left out. ``None`` reads
            all available history.
        known_event_ids: Ids already in ``events.jsonl``; those are skipped.
        recorded_at: Used as each event's ``detected_at``. Defaults to now.
    """
    key = source.stream_key(stream)
    recorded_at = recorded_at or utc_now()
    try:
        if stream.type == "commits":
            assert stream.path is not None  # the registry requires a path for commits
            history = github.history_commits(source.repository, stream.path, since=since)
        else:
            history = github.history_releases(source.repository, since=since)
    except RateLimitExceeded as error:
        return StreamBackfill(key, 0, (), False, str(error), rate_limited=True, reset_at=error.reset_at)
    except GitHubError as error:
        logger.warning("%s: backfill failed: %s", key, error)
        return StreamBackfill(key, 0, (), False, str(error))

    if not history.complete:
        logger.warning("%s: history cut off at the page cap; older changes are missing", key)

    # GitHub lists newest first; record oldest first, as check does.
    events = [
        make_event(source, stream, item, detected_at=recorded_at, origin="backfill")
        for item in reversed(history.items)
        # Same filter as check: a monorepo's other packages are not this stream.
        if stream.tag_prefix is None or getattr(item, "tag", "").startswith(stream.tag_prefix)
    ]
    new = tuple(event for event in events if event.event_id not in known_event_ids)
    return StreamBackfill(key, len(events), new, history.complete)


def run_backfill(
    sources: list[Source],
    store: Store,
    github: GitHubClient,
    *,
    only: Iterable[str] | None = None,
    since: str | None = None,
    now: Callable[[], str] = utc_now,
) -> BackfillSummary:
    """Backfill every stream (or those of the ``only`` sources) and append the new events.

    Events are appended once, at the end, in a ``finally`` block, so streams
    finished before a rate-limit stop or a crash are still saved.

    Raises:
        ValueError: If ``only`` names a source id that isn't in the registry.
    """
    selected = select_streams(sources, only)
    known_event_ids = store.load_event_ids()
    results: list[StreamBackfill] = []

    try:
        for source, stream in selected:
            result = backfill_stream(
                source, stream, github, since=since, known_event_ids=known_event_ids, recorded_at=now()
            )
            results.append(result)
            if result.rate_limited:
                logger.warning("Rate limit reached at %s; stopping. Resets at %s.", result.stream_key, result.reset_at)
                break
    finally:
        store.append_events(event for result in results for event in result.events)

    last = results[-1] if results else None
    return BackfillSummary(
        results=tuple(results),
        new_events=sum(len(r.events) for r in results),
        errors=sum(1 for r in results if r.error is not None),
        rate_limited=bool(last and last.rate_limited),
        reset_at=last.reset_at if last and last.rate_limited else None,
    )

