"""The ``manifest`` command: turn recorded changes into a document list for ingestion.

``check`` and ``backfill`` record *that* something changed (``events.jsonl``).
``manifest`` works out *which documents* those changes produced and writes
them to a manifest file (``data/manifests/<time>.json``) in the format
``rag/scripts/ingest.py --manifest`` reads. Ingestion then downloads, chunks
and embeds them. ``manifest`` downloads no file content itself.

For each stream that has ``documents`` rules in ``sources.json``:

1. Choose the versions (events) to look at. On a stream's first run only its
   newest event, so the corpus starts with the current documents; after
   that, every event newer than the last one processed. Older history can be
   added deliberately later.
2. For each version, list the rule folders as they were at that commit (a
   release tag is first resolved to its commit, because tags can be moved).
3. Compare each wanted file's blob hash (git's hash of its content) with the
   hash of the version last handed to ingestion. Only new or changed files
   become manifest entries.

A folder or named file that is missing at an *older* version is skipped (it
didn't exist yet: Stripe's ``latest/`` only appeared in January 2026). Missing
at a stream's *newest* version it is an error, since every document we
configured exists today, so the rule itself must be wrong.

Saving: the manifest file first, then ``manifest_state.json``. A crash in
between makes the next run write the same entries again, which ingestion
tolerates. Runs on the same data folder are not coordinated.
"""

import fnmatch
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

from bridgewatch_monitor.check import select_streams
from bridgewatch_monitor.github import GitHubClient, GitHubError, RateLimitExceeded, RepoFile
from bridgewatch_monitor.models import (
    ChangeEvent,
    DocumentRule,
    DocumentVersion,
    ManifestEntry,
    ManifestState,
    Source,
    Stream,
    StreamProgress,
    utc_now,
)
from bridgewatch_monitor.store import Store

logger = logging.getLogger(__name__)


class _MissingDocument(Exception):
    """A configured folder or file doesn't exist at a stream's newest version."""


@dataclass(frozen=True)
class StreamManifest:
    """The outcome of one stream's manifest step.

    Attributes:
        stream_key: Which stream.
        status: ``"ok"``, ``"watch only"`` (no ``documents`` rules), ``"no
            events"`` (nothing recorded yet), or ``"error"``.
        entries: New document versions for ingestion, oldest first.
        versions_checked: How many events (versions) were fully looked at.
        unchanged: Files whose content matched the version already handed
            to ingestion, so they were skipped.
        progress: The stream's new progress to save, or ``None`` to keep
            the saved one (nothing was completed).
        documents: Updated last-version records, per ``document_key``.
        error: What went wrong, if ``status == "error"``.
        rate_limited: ``True`` if the rate limit stopped this stream.
        reset_at: When the rate limit resets, if known.
    """

    stream_key: str
    status: str
    entries: tuple[ManifestEntry, ...] = ()
    versions_checked: int = 0
    unchanged: int = 0
    progress: StreamProgress | None = None
    documents: dict[str, DocumentVersion] = field(default_factory=dict)
    error: str | None = None
    rate_limited: bool = False
    reset_at: str | None = None


@dataclass(frozen=True)
class ManifestSummary:
    """What one ``run_manifest`` did, for the command line to report.

    Attributes:
        results: One ``StreamManifest`` per stream, in registry order.
        entries: Total entries written.
        errors: Streams that failed.
        rate_limited: ``True`` if the run stopped early on the rate limit.
        reset_at: When the rate limit resets, if the run was stopped.
        manifest_path: The manifest file written, or ``None`` if nothing changed.
    """

    results: tuple[StreamManifest, ...]
    entries: int
    errors: int
    rate_limited: bool
    reset_at: str | None
    manifest_path: Path | None


# -- one stream --------------------------------------------------------------


def manifest_stream(
    source: Source,
    stream: Stream,
    events: Iterable[ChangeEvent],
    github: GitHubClient,
    state: ManifestState,
) -> StreamManifest:
    """Work out which documents of one stream are new or changed. Writes nothing.

    Progress only moves past events that were looked at completely, so after
    an error the next run resumes at the event that failed.

    Args:
        source, stream: From the registry.
        events: Every recorded event (all streams); this stream's are picked out.
        github: The client used for folder listings and tag resolution.
        state: What earlier runs processed.
    """
    key = source.stream_key(stream)
    if not stream.documents:
        return StreamManifest(key, "watch only")

    # Sorted by time, with the id as a tie-breaker; duplicates (possible if a
    # backfill overlapped a scheduled check) are dropped.
    by_id = {event.event_id: event for event in events if event.stream_key == key}
    stream_events = sorted(by_id.values(), key=lambda event: (event.occurred_at, event.event_id))
    if not stream_events:
        return StreamManifest(key, "no events")
    newest = stream_events[-1]

    progress = state.streams.get(key)
    if progress is None:
        candidates = [newest]  # first run: start from the current documents
    else:
        done = (progress.last_event_at, progress.last_event_id)
        candidates = [event for event in stream_events if (event.occurred_at, event.event_id) > done]

    known = dict(state.documents)
    updates: dict[str, DocumentVersion] = {}
    entries: list[ManifestEntry] = []
    unchanged = 0
    checked = 0
    completed: ChangeEvent | None = None
    failure: dict = {}

    try:
        for event in candidates:
            version_entries, version_updates, version_unchanged = _look_at_version(
                source, stream, event, github, known, is_newest=event is newest
            )
            # Only now, with the whole version done, record its results.
            entries.extend(version_entries)
            updates.update(version_updates)
            known.update(version_updates)
            unchanged += version_unchanged
            checked += 1
            completed = event
    except RateLimitExceeded as error:
        failure = {"error": str(error), "rate_limited": True, "reset_at": error.reset_at}
    except (GitHubError, _MissingDocument) as error:
        logger.warning("%s: manifest failed: %s", key, error)
        failure = {"error": str(error)}

    return StreamManifest(
        key,
        "error" if failure else "ok",
        tuple(entries),
        checked,
        unchanged,
        StreamProgress(completed.event_id, completed.occurred_at) if completed else None,
        updates,
        **failure,
    )


def _look_at_version(
    source: Source,
    stream: Stream,
    event: ChangeEvent,
    github: GitHubClient,
    known: dict[str, DocumentVersion],
    *,
    is_newest: bool,
) -> tuple[list[ManifestEntry], dict[str, DocumentVersion], int]:
    """Compare the documents at one version with what ingestion already has.

    Returns the new entries, the updated last-version records, and how many
    files were unchanged.
    """
    commit_sha = event.ref if stream.type == "commits" else github.resolve_commit_sha(source.repository, event.ref)
    entries: list[ManifestEntry] = []
    updates: dict[str, DocumentVersion] = {}
    unchanged = 0

    for rule in stream.documents:
        files = _list_rule_folder(source, rule, commit_sha, github, is_newest=is_newest)
        if files is None:
            continue  # the folder didn't exist yet at this older version
        for repo_file in _match(rule, files, is_newest=is_newest, where=f"{source.repository}@{event.ref}"):
            document_key = f"{source.repository}:{repo_file.path}"
            previous = known.get(document_key)
            if previous is not None and previous.blob_sha == repo_file.sha:
                unchanged += 1
                continue
            entries.append(_entry(source, stream, event, commit_sha, repo_file, rule))
            updates[document_key] = DocumentVersion(repo_file.sha, commit_sha, event.occurred_at)
    return entries, updates, unchanged


def _list_rule_folder(
    source: Source, rule: DocumentRule, commit_sha: str, github: GitHubClient, *, is_newest: bool
) -> dict[str, RepoFile] | None:
    """The files (not subfolders) in ``rule.folder`` at ``commit_sha``, by name.

    ``None`` means the folder didn't exist at this older version.
    """
    try:
        listing = github.list_directory(source.repository, rule.folder, commit_sha)
    except GitHubError as error:
        if error.status == 404 and not isinstance(error, RateLimitExceeded):
            if is_newest:
                raise _MissingDocument(
                    f"folder {rule.folder or '(top)'!r} not found in {source.repository} at its newest version; "
                    "check the documents rule in sources.json"
                ) from None
            return None
        raise
    return {entry.name: entry for entry in listing if entry.type == "file"}


def _match(rule: DocumentRule, files: dict[str, RepoFile], *, is_newest: bool, where: str) -> list[RepoFile]:
    """The files a rule selects, in name order.

    A plain file name (no wildcard) that is missing at the newest version is
    an error; at an older version it simply didn't exist yet.
    """
    selected: dict[str, RepoFile] = {}
    for pattern in rule.files:
        names = [name for name in files if fnmatch.fnmatchcase(name, pattern)]
        if not names and not _has_wildcard(pattern) and is_newest:
            folder = f"{rule.folder}/" if rule.folder else ""
            raise _MissingDocument(f"{folder}{pattern} not found in {where}; check the documents rule in sources.json")
        for name in names:
            selected[name] = files[name]
    return [selected[name] for name in sorted(selected)]


def _has_wildcard(pattern: str) -> bool:
    return any(char in pattern for char in "*?[")


def _entry(
    source: Source, stream: Stream, event: ChangeEvent, commit_sha: str, repo_file: RepoFile, rule: DocumentRule
) -> ManifestEntry:
    """Build the manifest entry for one document version (format agreed with ingestion)."""
    date = event.occurred_at[:10]
    if stream.type == "releases":
        sdk_version = re.sub(r"^v(?=\d)", "", event.ref)  # v3.33.0 -> 3.33.0; 2.10.0 unchanged
        label = f"{event.ref}, {date}"
    else:
        sdk_version = None
        label = date
    return ManifestEntry(
        source_type="external",
        provider=source.integration,
        title=f"{source.repository}: {repo_file.path} ({label})",
        # Pinned to the commit, so this URL always returns exactly this version.
        source_uri=f"https://raw.githubusercontent.com/{source.repository}/{commit_sha}/{quote(repo_file.path)}",
        api_version=None,
        sdk_version=sdk_version,
        symbol=None,
        integration=source.integration,
        source_kind=source.source_kind,
        repository=source.repository,
        path=repo_file.path,
        commit_sha=commit_sha,
        committed_at=event.occurred_at,
        change_event_id=event.event_id,
        document_key=f"{source.repository}:{repo_file.path}",
        blob_sha=repo_file.sha,
        format=rule.format,
        packages=source.packages,
    )


# -- every stream ------------------------------------------------------------


def run_manifest(
    sources: list[Source],
    store: Store,
    github: GitHubClient,
    *,
    only: Iterable[str] | None = None,
    now: Callable[[], str] = utc_now,
) -> ManifestSummary:
    """Run the manifest step for every stream (or the ``only`` sources) and save.

    Writes one manifest file if anything is new, then ``manifest_state.json``.
    Both happen in a ``finally`` block, so streams finished before a
    rate-limit stop or a crash are still saved.

    Raises:
        ValueError: If ``only`` names a source id that isn't in the registry.
    """
    selected = select_streams(sources, only)
    events = store.load_events()
    saved = store.load_manifest_state()
    streams = dict(saved.streams)
    documents = dict(saved.documents)
    results: list[StreamManifest] = []
    manifest_path: Path | None = None

    try:
        for source, stream in selected:
            # Each stream sees the documents recorded by the streams before it.
            result = manifest_stream(source, stream, events, github, ManifestState(streams, documents))
            results.append(result)
            if result.progress is not None:
                streams[result.stream_key] = result.progress
            documents.update(result.documents)
            if result.rate_limited:
                logger.warning("Rate limit reached at %s; stopping. Resets at %s.", result.stream_key, result.reset_at)
                break
    finally:
        entries = [entry for result in results for entry in result.entries]
        if entries:
            manifest_path = store.write_manifest(entries, now())
        if streams != saved.streams or documents != saved.documents:
            store.save_manifest_state(ManifestState(streams, documents))

    last = results[-1] if results else None
    return ManifestSummary(
        results=tuple(results),
        entries=sum(len(result.entries) for result in results),
        errors=sum(1 for result in results if result.status == "error"),
        rate_limited=bool(last and last.rate_limited),
        reset_at=last.reset_at if last and last.rate_limited else None,
        manifest_path=manifest_path,
    )
