"""Data shapes shared across the monitor.

These classes describe *what* the monitor watches. They are filled in by
``registry.py`` from ``sources.json`` and read by the rest of the monitor.

Vocabulary used throughout the code:

- A **source** is one upstream repository playing one role for one
  integration, e.g. Stripe's OpenAPI spec repo ``stripe/openapi``.
- A **stream** is one kind of change we watch on a source: either commits
  that touch a specific path, or the repository's GitHub releases. One source
  can have several streams (Stripe's spec repo has two).

The second half of this file describes what the monitor *produces* and saves
in its data folder (see ``store.py``):

- ``StreamState``: one stream's entry in ``state.json``, i.e. what the
  monitor last saw, so the next run knows what is new.
- ``ChangeEvent``: one line of ``events.jsonl``, one detected upstream change.
- ``PollRecord``: one line of ``polls.jsonl``, one check of one stream,
  whether or not anything changed.
- ``ManifestEntry``: one item of a manifest file, one document version for
  ingestion; ``ManifestState`` is ``manifest``'s memory between runs.

All timestamps are UTC strings in ISO 8601 form, e.g. ``2026-10-17T15:30:00Z``,
the same format GitHub's API uses, so values from both compare cleanly.
"""

import hashlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

# The two kinds of change a stream can watch.
#   commits:  new commits touching one path (a file or a directory)
#   releases: new published GitHub releases
StreamType = Literal["commits", "releases"]

# How an event was recorded.
#   check:    noticed live by a scheduled/manual check; detected_at is real
#   backfill: reconstructed later from GitHub's history; detected_at is only
#             when it was recorded, so it says nothing about detection delay
EventOrigin = Literal["check", "backfill"]

# What the repository contains. This tells downstream consumers (e.g. the
# ingestion pipeline) how to treat the content, and keeps API specifications
# separate from SDK code. Add new kinds here when new sources need them.
SourceKind = Literal["openapi_spec", "sdk_source"]


# How a document's text is structured, which decides how ingestion chunks it.
#   markdown:     changelogs, upgrade guides; ingestion's chunker handles these
#   openapi_json: OpenAPI specs; need a spec-aware chunker (Matthew's, planned),
#                 so ingestion skips them until it exists
DocumentFormat = Literal["markdown", "openapi_json"]

# Package registries a source's releases can be published to.
Ecosystem = Literal["pypi", "npm"]


@dataclass(frozen=True)
class Package:
    """A published package whose versions are a source's releases.

    Declared per source in ``sources.json`` and copied into every manifest
    entry, so ingested documents say which package they document. The RAG
    API uses it to answer "what is the latest version of pypi:openai?" from
    the ingested documents.

    Attributes:
        ecosystem: The registry, ``"pypi"`` or ``"npm"``.
        name: The package name there. PyPI names are stored normalized
            (lowercase, runs of ``-_.`` as ``-``), as PyPI compares them.
    """

    ecosystem: Ecosystem
    name: str


@dataclass(frozen=True)
class DocumentRule:
    """Which files of a stream ``manifest`` hands to ingestion (from ``sources.json``).

    Example: ``folder="spec/json", files=("*.json",), format="openapi_json"``
    selects every JSON spec in Twilio's ``spec/json`` folder.

    Attributes:
        folder: Folder inside the repository; ``""`` for the top folder.
        files: File names in that folder. Patterns like ``*.json`` are allowed
            (shell-style wildcards). A name without a wildcard must exist in
            the stream's newest version, or ``manifest`` reports an error.
        format: How the files are structured (see ``DocumentFormat``).
    """

    folder: str
    files: tuple[str, ...]
    format: DocumentFormat


@dataclass(frozen=True)
class Stream:
    """One kind of change to watch on a source.

    Attributes:
        type: ``"commits"`` or ``"releases"``.
        path: Repository path to watch, for commits streams only. GitHub's
            commits endpoint filters by a single path per request, so each
            commits stream watches exactly one path. ``None`` for releases.
        notes: Free-text explanation of why this stream is watched.
        documents: Files whose new versions ``manifest`` hands to ingestion.
            Empty for streams watched only for their timing (e.g. Stripe's
            legacy spec, whose content duplicates ``latest/``).
        tag_prefix: Releases streams only. Keep only releases whose tag
            starts with this text, e.g. ``"sdk-v"`` in a monorepo that also
            publishes ``vertex-sdk-v1.2.0`` for a different package. ``None``
            keeps every release.
    """

    type: StreamType
    path: str | None = None
    notes: str | None = None
    documents: tuple[DocumentRule, ...] = ()
    tag_prefix: str | None = None


@dataclass(frozen=True)
class Source:
    """One monitored upstream repository and the streams watched on it.

    Attributes:
        id: Short unique name, e.g. ``"stripe-openapi"``. Used in stream keys,
            so it must stay stable once events have been recorded.
        integration: The API/service family this source belongs to, e.g.
            ``"stripe"``. Several sources can share one integration.
        source_kind: What the repository contains (see ``SourceKind``).
        repository: GitHub repository in ``owner/name`` form.
        streams: The streams watched on this repository.
        notes: Free-text explanation of the source and its quirks.
        packages: Packages whose versions are this source's release tags,
            e.g. ``pypi:openai`` for ``openai/openai-python``. Empty when the
            releases are not package versions (Twilio's spec releases) or
            there are none.
        notify: Whether this source's changes are sent to subscribers.
            ``False`` makes it *evidence only*: still checked, fetched and
            ingested so the agent can search it, but never the trigger for
            an analysis. Used for API specs, which change several times a
            week and have no version a repository could pin; the SDK
            releases built from them are what subscribers hear about.
    """

    id: str
    integration: str
    source_kind: SourceKind
    repository: str
    streams: tuple[Stream, ...]
    notes: str | None = None
    packages: tuple[Package, ...] = ()
    notify: bool = True

    def stream_key(self, stream: Stream) -> str:
        """Return the unique, stable key identifying ``stream`` on this source.

        The key is used to look up a stream's saved state and to label its
        events and poll records, so it must never change for an existing
        stream. Format: ``source_id:stream_type`` plus ``:path`` for commits.

        Examples:
            ``stripe-openapi:commits:latest/openapi.spec3.json``
            ``openai-python:releases``
        """
        key = f"{self.id}:{stream.type}"
        if stream.path is not None:
            key += f":{stream.path}"
        return key


# ---------------------------------------------------------------------------
# What the monitor produces
# ---------------------------------------------------------------------------


def utc_now() -> str:
    """Return the current time as an ISO 8601 UTC string, e.g. ``2026-10-17T15:30:00Z``.

    Seconds precision matches GitHub's timestamps; sub-second timing is
    recorded separately in ``PollRecord.duration_ms``.
    """
    now = datetime.now(UTC).replace(microsecond=0)
    return now.isoformat().replace("+00:00", "Z")


def make_event_id(stream_key: str, ref: str) -> str:
    """Return a deterministic id for the change ``ref`` on the stream ``stream_key``.

    The same change always gets the same id (a SHA-256 hash of the two
    values), no matter when or how often it is detected. That is what makes
    a repeated run harmless: if a crash makes the monitor detect a change a
    second time, the id is already in ``events.jsonl`` and the duplicate is
    skipped.

    Args:
        stream_key: From ``Source.stream_key``, e.g. ``openai-python:releases``.
        ref: The commit SHA (commits streams) or release tag (releases streams).
    """
    return hashlib.sha256(f"{stream_key}@{ref}".encode()).hexdigest()


@dataclass(frozen=True)
class StreamState:
    """What the monitor last saw on one stream (one entry in ``state.json``).

    A stream with no saved state has never been checked; its first check
    records a baseline instead of emitting events.

    Attributes:
        etag: GitHub's fingerprint of the last response. Sent back as
            ``If-None-Match`` so GitHub can answer "304 Not Modified" cheaply.
        last_sha: Newest commit seen (commits streams only). The next check
            looks for commits newer than this one.
        seen_release_ids: GitHub ids of the releases seen on the latest check
            (releases streams only). A release whose id is not here is new.
        last_checked_at: When this stream was last checked.
        last_changed_at: When the newest change seen happened upstream
            (commit date or release publish date).
    """

    etag: str | None = None
    last_sha: str | None = None
    seen_release_ids: tuple[int, ...] = ()
    last_checked_at: str | None = None
    last_changed_at: str | None = None


@dataclass(frozen=True)
class ChangeEvent:
    """One detected upstream change (one line in ``events.jsonl``).

    Events are only ever appended, never edited. ``fetch`` reads them to know
    what to download, and the scheduling model trains on their timestamps.
    An event records *that* something changed; it makes no claim that the
    change matters to anyone. That is decided downstream.

    Attributes:
        event_id: From ``make_event_id``; identical for repeat detections.
        source_id, integration, source_kind, repository: Copied from the
            source in ``sources.json``.
        stream: ``"commits"`` or ``"releases"``.
        path: The watched path for commits streams; ``None`` for releases.
        ref: Commit SHA, or release tag such as ``v3.33.0``.
        title: First line of the commit message, or the release name.
        occurred_at: When the change happened upstream: the commit's
            *committer* date (when it landed on the branch, not when it was
            first written) or the release's ``published_at``.
        detected_at: When the monitor recorded it. For ``origin == "check"``,
            ``detected_at - occurred_at`` is the detection delay used to
            compare polling schedules; for backfilled events it isn't.
        url: Link to the commit or release on GitHub.
        prerelease: ``True``/``False`` for releases; ``None`` for commits.
        origin: ``"check"`` (noticed live) or ``"backfill"`` (reconstructed
            from history). Anything measuring detection delay must keep only
            ``"check"`` events. Lines written before this field existed have
            no ``origin`` and load as ``"check"``, which is what they were.
    """

    event_id: str
    source_id: str
    integration: str
    source_kind: str
    repository: str
    stream: StreamType
    path: str | None
    ref: str
    title: str
    occurred_at: str
    detected_at: str
    url: str
    prerelease: bool | None
    # Has a default so older events.jsonl lines, which lack it, still load.
    origin: EventOrigin = "check"

    @property
    def stream_key(self) -> str:
        """The key of the stream this event came from (same format as ``Source.stream_key``)."""
        key = f"{self.source_id}:{self.stream}"
        return f"{key}:{self.path}" if self.path is not None else key


@dataclass(frozen=True)
class PollRecord:
    """One check of one stream (one line in ``polls.jsonl``).

    Recorded for every check, including the ones that found nothing, because
    the cost of checking (number of requests, bytes) is what a smarter
    schedule is supposed to reduce.

    Attributes:
        checked_at: When the check ran.
        stream_key: Which stream was checked.
        status: HTTP status of the main response: 304 (not modified),
            200 (new data), or an error code. ``None`` if no response arrived
            at all (e.g. a network failure).
        new_events: How many change events this check produced.
        bytes: Size of the response body (0 for a 304).
        duration_ms: How long the check took, in milliseconds.
        ratelimit_remaining: GitHub requests left in the current hour, from
            the response headers; ``None`` if unknown.
        baseline: ``True`` on a stream's first check, which records the
            current state and emits no events.
        gap: ``True`` if the previously seen commit could not be found, so
            some changes between this check and the last may be missing.
        error: What went wrong, if the check failed; otherwise ``None``.
    """

    checked_at: str
    stream_key: str
    status: int | None
    new_events: int
    bytes: int
    duration_ms: int
    ratelimit_remaining: int | None
    baseline: bool
    gap: bool
    error: str | None


# ---------------------------------------------------------------------------
# What manifest produces
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ManifestEntry:
    """One document version for ingestion (one item of a manifest file).

    A manifest file is a JSON list of these, read by
    ``rag/scripts/ingest.py --manifest``. The first seven fields are the
    format ingestion already uses for ``docs/sources.json``; the rest are
    provenance, which ingestion stores in ``documents.metadata`` unchanged.
    Ingestion downloads ``source_uri`` and sets ``retrieved_at`` and
    ``content_hash`` itself, so they are not here.

    Attributes:
        source_type: Always ``"external"``: upstream documentation.
        provider: The integration, e.g. ``"stripe"``.
        title: Human-readable label, e.g.
            ``"stripe/openapi: latest/openapi.spec3.json (2026-09-30)"``.
        source_uri: Raw file URL pinned to ``commit_sha``, so it always
            returns exactly this version.
        api_version: Always ``None``: a spec commit is not proof of a
            deployed API version (agreed with ingestion).
        sdk_version: The release tag without a leading ``v`` (``"3.33.0"``)
            for release streams; ``None`` for commit streams.
        symbol: ``None``; whole files aren't about one endpoint. A spec
            chunker would set symbols per chunk.
        integration, source_kind, repository: Copied from the source.
        path: The file's path inside the repository.
        commit_sha: The commit this version is pinned to (release tags are
            resolved to their commit, because tags can be moved).
        committed_at: When this version appeared upstream: commit date, or
            release publish date. Ingestion marks, per ``document_key``, the
            version with the latest ``committed_at`` as current.
        change_event_id: The ``ChangeEvent`` this version came from.
        document_key: ``repository:path``; identical for every version of
            the same file, so ingestion can group versions.
        blob_sha: Git's hash of the file content; ``manifest`` compares it to
            skip versions whose content didn't change.
        format: ``"markdown"`` or ``"openapi_json"``; ingestion skips formats
            it can't chunk yet.
        packages: Copied from the source: the packages this document is a
            version of. With ``sdk_version`` it tells the RAG API the newest
            ingested version of each package.
    """

    source_type: str
    provider: str
    title: str
    source_uri: str
    api_version: str | None
    sdk_version: str | None
    symbol: str | None
    integration: str
    source_kind: str
    repository: str
    path: str
    commit_sha: str
    committed_at: str
    change_event_id: str
    document_key: str
    blob_sha: str
    format: DocumentFormat
    packages: tuple[Package, ...] = ()


@dataclass(frozen=True)
class StreamProgress:
    """The newest event of one stream that ``manifest`` has processed.

    The next run looks only at that stream's events after this one.
    """

    last_event_id: str
    last_event_at: str


@dataclass(frozen=True)
class DocumentVersion:
    """The last version of one document that ``manifest`` handed to ingestion."""

    blob_sha: str
    commit_sha: str
    committed_at: str


@dataclass(frozen=True)
class ManifestState:
    """What ``manifest`` remembers between runs (``manifest_state.json``).

    Attributes:
        streams: Progress per stream key.
        documents: Last version handed to ingestion, per ``document_key``.
    """

    streams: dict[str, StreamProgress]
    documents: dict[str, DocumentVersion]
