"""The ``check`` command: find out what changed upstream since the last run.

This is where the other modules meet. For every stream in the registry it
asks GitHub (``github.py``) for the latest commits or releases, compares them
with what was seen last time (``state.json`` via ``store.py``), and produces:

- a ``ChangeEvent`` for every new commit or release,
- a ``PollRecord`` describing the check itself, changed or not,
- the stream's new ``StreamState`` for the next run.

``check`` only *records* changes. Downloading the changed files is ``fetch``'s
job, and deciding whether a change matters happens further downstream.

The work is split in two:

- ``check_stream`` checks one stream and returns its results. It never
  touches the disk, which is what makes it easy to test.
- ``run_check`` checks every stream and saves all results once, at the end,
  in the order events -> polls -> state (see ``store.py`` for why that order
  makes a crash harmless).
"""

import json
import logging
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

from bridgewatch_monitor.github import Commit, GitHubClient, GitHubError, ListResult, RateLimitExceeded, Release
from bridgewatch_monitor.models import (
    ChangeEvent,
    EventOrigin,
    PollRecord,
    Source,
    Stream,
    StreamState,
    make_event_id,
    utc_now,
)
from bridgewatch_monitor.store import Store

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StreamCheck:
    """The outcome of checking one stream.

    Attributes:
        stream_key: Which stream was checked.
        events: New changes, oldest first, already filtered for duplicates.
        poll: The record of this check, for ``polls.jsonl``.
        state: The stream's new state to save, or ``None`` to leave its saved
            state untouched (after an error, so the next run retries from
            the same point).
        rate_limited: ``True`` if GitHub's rate limit stopped this check;
            ``run_check`` then stops the whole run.
        reset_at: When the rate limit resets, if known.
    """

    stream_key: str
    events: tuple[ChangeEvent, ...]
    poll: PollRecord
    state: StreamState | None
    rate_limited: bool = False
    reset_at: str | None = None


@dataclass(frozen=True)
class CheckSummary:
    """What one ``run_check`` did, for the command line to report.

    Attributes:
        results: One ``StreamCheck`` per stream checked, in order.
        new_events: Total events recorded across all streams.
        errors: Number of streams whose check failed.
        rate_limited: ``True`` if the run stopped early on the rate limit.
        reset_at: When the rate limit resets, if the run was stopped.
    """

    results: tuple[StreamCheck, ...]
    new_events: int
    errors: int
    rate_limited: bool
    reset_at: str | None


# -- one stream --------------------------------------------------------------


def check_stream(
    source: Source,
    stream: Stream,
    state: StreamState | None,
    github: GitHubClient,
    *,
    known_event_ids: set[str] | frozenset[str] = frozenset(),
    checked_at: str | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> StreamCheck:
    """Check one stream and return its events, poll record and new state.

    Four outcomes:

    1. No saved ``state``: a *baseline*. Record what is there now and emit
       no events (history is ``backfill``'s job).
    2. GitHub answers 304: nothing changed; only ``last_checked_at`` moves.
    3. GitHub answers 200: every commit/release not seen before becomes an
       event, and the state moves forward.
    4. GitHub fails: an error poll record, and the saved state is left as it
       was so the next run tries again from the same point.

    Args:
        source, stream: What to check, from the registry.
        state: This stream's saved state, or ``None`` if never checked.
        github: The client used to ask GitHub.
        known_event_ids: Ids already in ``events.jsonl``. Events with these
            ids are dropped, so a change detected again after a crash isn't
            recorded twice.
        checked_at: Timestamp for this check (also each event's
            ``detected_at``). Defaults to now.
        clock: Measures how long the GitHub call took; replaceable in tests.
    """
    key = source.stream_key(stream)
    checked_at = checked_at or utc_now()
    baseline = state is None
    etag = state.etag if state else None

    started = clock()
    try:
        if stream.type == "commits":
            assert stream.path is not None  # the registry requires a path for commits
            until_sha = state.last_sha if state else None
            result = github.list_commits(source.repository, stream.path, etag=etag, until_sha=until_sha)
        else:
            result = github.list_releases(source.repository, etag=etag)
    except RateLimitExceeded as error:
        poll = _failed_poll(key, checked_at, error, _elapsed_ms(clock, started))
        return StreamCheck(key, (), poll, None, rate_limited=True, reset_at=error.reset_at)
    except GitHubError as error:
        logger.warning("%s: check failed: %s", key, error)
        return StreamCheck(key, (), _failed_poll(key, checked_at, error, _elapsed_ms(clock, started)), None)
    duration_ms = _elapsed_ms(clock, started)

    def poll(new_events: int = 0, gap: bool = False, error: str | None = None) -> PollRecord:
        return PollRecord(
            checked_at=checked_at,
            stream_key=key,
            status=result.status,
            new_events=new_events,
            bytes=result.bytes,
            duration_ms=duration_ms,
            ratelimit_remaining=result.ratelimit_remaining,
            baseline=baseline and error is None,
            gap=gap,
            error=error,
        )

    # 1. Baseline: remember the current state, emit nothing.
    if state is None:
        if stream.type == "commits" and not result.items:
            # GitHub answers an unknown path with an empty list, not a 404,
            # so a typo in sources.json would otherwise watch nothing forever.
            # Report it on every run until the path is fixed.
            message = f"no commits touch path {stream.path!r} in {source.repository}; check the path in sources.json"
            logger.warning("%s: %s", key, message)
            return StreamCheck(key, (), poll(error=message), None)
        return StreamCheck(key, (), poll(), _baseline_state(stream, result, checked_at))

    # 2. Not modified: nothing new.
    if result.not_modified:
        return StreamCheck(key, (), poll(), replace(state, last_checked_at=checked_at))

    # 3. Something changed: work out which items are new (newest first, as
    # GitHub lists them) and move the state forward.
    new_state = replace(state, etag=result.etag, last_checked_at=checked_at)
    new_items: list[Commit] | list[Release]
    if stream.type == "commits":
        # list_commits already stopped at last_sha, so everything it
        # returned is new.
        new_items = list(result.items)
        if new_items:
            new_state = replace(new_state, last_sha=new_items[0].sha)
        # last_sha never reached: commits between the last check and the
        # oldest one returned may be missing.
        gap = not result.found_until_sha
    else:
        seen = set(state.seen_release_ids)
        # A monorepo's other packages (e.g. vertex-sdk-v1.2.0 next to
        # sdk-v1.20.0) are remembered as seen but never become events.
        unseen = [release for release in result.items if release.id not in seen]
        new_items = [release for release in unseen if _matches_prefix(stream, release)]
        new_state = replace(new_state, seen_release_ids=tuple(release.id for release in result.items))
        # No release on the page was seen before, so more new releases may
        # be hiding beyond this one page.
        gap = bool(seen) and bool(unseen) and len(unseen) == len(result.items)

    if new_items:
        new_state = replace(new_state, last_changed_at=max(_occurred_at(item) for item in new_items))
    if gap:
        logger.warning("%s: gap: some changes since the last check may be missing", key)

    # events.jsonl is written oldest first, so it reads in time order.
    events = [make_event(source, stream, item, detected_at=checked_at) for item in reversed(new_items)]
    fresh = tuple(event for event in events if event.event_id not in known_event_ids)

    return StreamCheck(key, fresh, poll(new_events=len(fresh), gap=gap), new_state)


# -- every stream ------------------------------------------------------------


def run_check(
    sources: list[Source],
    store: Store,
    github: GitHubClient,
    *,
    only: Iterable[str] | None = None,
    now: Callable[[], str] = utc_now,
) -> CheckSummary:
    """Check every stream (or those of the ``only`` sources) and save the results.

    Results are saved once, at the end, in the order events -> polls ->
    state. The save happens in a ``finally`` block, so if the run stops
    early (rate limit, or an unexpected crash) the streams already checked
    are still saved.

    Saved state for streams that are no longer in the registry is kept, so
    a stream that is added back continues where it left off.

    Raises:
        ValueError: If ``only`` names a source id that isn't in the registry.
    """
    selected = select_streams(sources, only)
    state = store.load_state()
    model_path = os.getenv("BRIDGEWATCH_POLL_MODEL")
    intervals = json.loads(Path(model_path).read_text())["median_hours"] if model_path else {}
    known_event_ids = store.load_event_ids()
    results: list[StreamCheck] = []

    try:
        for source, stream in selected:
            key = source.stream_key(stream)
            checked_at = now()
            previous = state.get(key)
            if key in intervals and previous and previous.last_checked_at:
                elapsed = datetime.fromisoformat(checked_at) - datetime.fromisoformat(previous.last_checked_at)
                # Aim for 48 observations per typical release interval, bounded to 5–360 minutes.
                interval_seconds = min(21600, max(300, intervals[key] * 3600 / 48))
                if 0 <= elapsed.total_seconds() < interval_seconds:
                    continue
            result = check_stream(
                source, stream, state.get(key), github, known_event_ids=known_event_ids, checked_at=checked_at
            )
            results.append(result)
            if result.rate_limited:
                logger.warning("Rate limit reached at %s; stopping. Resets at %s.", key, result.reset_at)
                break
    finally:
        _save(store, state, results)

    last = results[-1] if results else None
    return CheckSummary(
        results=tuple(results),
        new_events=sum(len(r.events) for r in results),
        errors=sum(1 for r in results if r.poll.error is not None),
        rate_limited=bool(last and last.rate_limited),
        reset_at=last.reset_at if last and last.rate_limited else None,
    )


# -- helpers -----------------------------------------------------------------


def select_streams(sources: list[Source], only: Iterable[str] | None) -> list[tuple[Source, Stream]]:
    """Return the (source, stream) pairs to work on, in registry order.

    Shared by ``check`` and ``backfill``. ``only`` limits it to those source ids.
    """
    if only is not None:
        wanted = set(only)
        unknown = wanted - {source.id for source in sources}
        if unknown:
            raise ValueError(f"Unknown source id(s): {', '.join(sorted(unknown))}")
        sources = [source for source in sources if source.id in wanted]
    return [(source, stream) for source in sources for stream in source.streams]


def _save(store: Store, state: dict[str, StreamState], results: list[StreamCheck]) -> None:
    """Save the run's results in the crash-safe order: events, polls, state."""
    if not results:
        return
    store.append_events(event for result in results for event in result.events)
    store.append_polls(result.poll for result in results)
    # Start from the loaded state so entries of streams not checked this run
    # (or no longer in the registry) are kept.
    new_state = dict(state)
    for result in results:
        if result.state is not None:
            new_state[result.stream_key] = result.state
    store.save_state(new_state)


def _baseline_state(stream: Stream, result: ListResult, checked_at: str) -> StreamState:
    """State recorded on a stream's first check: what is there right now.

    Commits: the newest commit becomes ``last_sha`` (the caller has already
    rejected an empty list). Releases: every release on the page counts as
    seen; a repository with no releases yet is fine, its first release will
    be new.
    """
    items = result.items
    if stream.type == "commits":
        newest = items[0]
        return StreamState(
            etag=result.etag,
            last_sha=newest.sha,
            last_checked_at=checked_at,
            last_changed_at=newest.committed_at,
        )
    return StreamState(
        etag=result.etag,
        seen_release_ids=tuple(release.id for release in items),
        last_checked_at=checked_at,
        last_changed_at=max((release.published_at for release in items), default=None),
    )


def _matches_prefix(stream: Stream, release: Release) -> bool:
    """True if ``release`` belongs to this stream (see ``Stream.tag_prefix``)."""
    return stream.tag_prefix is None or release.tag.startswith(stream.tag_prefix)


def make_event(
    source: Source, stream: Stream, item: Commit | Release, *, detected_at: str, origin: EventOrigin = "check"
) -> ChangeEvent:
    """Turn a commit or release into a ``ChangeEvent``.

    Public because ``backfill`` builds its events with this same function:
    that guarantees a change gets the same ``event_id`` whichever command
    records it, so neither ever duplicates the other.
    """
    key = source.stream_key(stream)
    if isinstance(item, Commit):
        ref, title, url, prerelease = item.sha, item.title, item.url, None
    else:
        ref, title, url, prerelease = item.tag, item.name, item.url, item.prerelease
    return ChangeEvent(
        event_id=make_event_id(key, ref),
        source_id=source.id,
        integration=source.integration,
        source_kind=source.source_kind,
        repository=source.repository,
        stream=stream.type,
        path=stream.path,
        ref=ref,
        title=title,
        occurred_at=_occurred_at(item),
        detected_at=detected_at,
        url=url,
        prerelease=prerelease,
        origin=origin,
    )


def _occurred_at(item: Commit | Release) -> str:
    """When the change happened upstream: committer date or publish date."""
    return item.committed_at if isinstance(item, Commit) else item.published_at


def _failed_poll(key: str, checked_at: str, error: GitHubError, duration_ms: int) -> PollRecord:
    """Poll record for a check that GitHub didn't answer successfully."""
    return PollRecord(
        checked_at=checked_at,
        stream_key=key,
        status=error.status,
        new_events=0,
        # Unknown: a failed call doesn't report what it downloaded. Error
        # bodies are small, so this barely affects the cost totals.
        bytes=0,
        duration_ms=duration_ms,
        # Unknown too: a burst ("secondary") rate limit doesn't mean the
        # hourly allowance is used up.
        ratelimit_remaining=None,
        baseline=False,
        gap=False,
        error=str(error),
    )


def _elapsed_ms(clock: Callable[[], float], started: float) -> int:
    return round((clock() - started) * 1000)
