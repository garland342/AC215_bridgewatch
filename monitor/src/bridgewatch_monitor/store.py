"""Read and write the monitor's data folder.

This is the only module that touches the data folder. Everything else works
with the dataclasses from ``models.py``; conversion to and from JSON happens
here and nowhere else.

The data folder holds:

- ``state.json``: what was last seen on each stream. *Replaced* on every run.
- ``events.jsonl``: one detected change per line. Only ever *appended to*.
- ``polls.jsonl``: one check per line. Only ever *appended to*.
- ``manifest_state.json``: what ``manifest`` has processed. *Replaced* on
  every ``manifest`` run, like ``state.json``.
- ``manifests/<time>.json``: one file per ``manifest`` run that found
  something, for ingestion. Written once, never changed.
- ``notified.txt``: one ``<event_id> <owner/repo>`` line per change event
  ``notify`` delivered to a subscribed repository. Only ever *appended to*.
- ``subscribers.json``: the repositories subscribed to upstream changes,
  written by ``subscribe`` (or by hand) and read by ``notify``. Replaced
  whole on each change. ``monitor/subscribers.example.json`` shows the format.
- ``outbox/<event_id>.<owner>__<repo>.json``: one message per change event
  handed to BridgeWatch's hosted analysis worker, which moves it to
  ``outbox/done/`` once handled. Written once, never changed.

The folder defaults to ``monitor/data/``. Setting the ``MONITOR_DATA_DIR``
environment variable moves it somewhere else (for example a mounted Docker
volume); it changes where the files live, not what is in them.

Crash safety. A run can be interrupted at any moment, so:

1. ``state.json`` is replaced atomically (write a temporary file, then
   rename it over the real one), so it is never left half-written.
2. Callers save in the order *events, then polls, then state*. If a run
   dies before saving state, the next run detects the same changes again;
   their deterministic ``event_id`` values are already in ``events.jsonl``,
   so they are skipped instead of duplicated. Saving state first would risk
   losing those events forever.
3. An interrupted append can leave an incomplete last line in a ``.jsonl``
   file. Readers skip such a line with a warning, and the next append starts
   on a fresh line so it never joins onto the fragment.

Only one run should use a data folder at a time; concurrent runs are not
coordinated.
"""

import dataclasses
import json
import logging
import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any, TypeVar

from bridgewatch_monitor.models import (
    ChangeEvent,
    DocumentVersion,
    ManifestEntry,
    ManifestState,
    PollRecord,
    StreamProgress,
    StreamState,
)

logger = logging.getLogger(__name__)

# monitor/src/bridgewatch_monitor/store.py -> parents[2] is monitor/.
DEFAULT_DATA_DIR = Path(__file__).resolve().parents[2] / "data"

# A dataclass type (ChangeEvent or PollRecord) read back from a .jsonl file.
Record = TypeVar("Record", ChangeEvent, PollRecord)


class StoreError(RuntimeError):
    """Raised when a data file exists but cannot be trusted (corrupt or malformed).

    The monitor stops rather than guessing, because continuing with bad or
    missing state could silently skip upstream changes.
    """


def default_data_dir() -> Path:
    """Return ``$MONITOR_DATA_DIR`` if set, otherwise ``monitor/data/``."""
    override = os.environ.get("MONITOR_DATA_DIR")
    return Path(override) if override else DEFAULT_DATA_DIR


class Store:
    """Loads and saves the monitor's state and logs in one data folder.

    The folder is created on the first write. Reading from a folder or file
    that doesn't exist yet returns empty results, which is what a first run
    should see.
    """

    def __init__(self, data_dir: Path | None = None) -> None:
        """Use ``data_dir``, or ``default_data_dir()`` if not given."""
        self.data_dir = Path(data_dir) if data_dir is not None else default_data_dir()
        self.state_path = self.data_dir / "state.json"
        self.events_path = self.data_dir / "events.jsonl"
        self.polls_path = self.data_dir / "polls.jsonl"
        self.manifest_state_path = self.data_dir / "manifest_state.json"
        self.manifests_dir = self.data_dir / "manifests"
        self.notified_path = self.data_dir / "notified.txt"
        self.subscribers_path = self.data_dir / "subscribers.json"
        self.outbox_dir = self.data_dir / "outbox"

    # -- state.json ---------------------------------------------------------

    def load_state(self) -> dict[str, StreamState]:
        """Return the saved state of every stream, keyed by stream key.

        Returns an empty dict if ``state.json`` doesn't exist (first run).

        Raises:
            StoreError: If the file exists but is unreadable or has unexpected
                fields. Starting fresh instead would re-baseline every stream,
                and changes since the last good run would never be recorded.
        """
        if not self.state_path.exists():
            return {}
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise StoreError(
                f"{self.state_path} is not valid JSON ({error}). Fix or restore it. "
                "Deleting it makes the next run re-baseline every stream, and changes "
                "since the last good run will not become events."
            ) from None
        if not isinstance(data, dict):
            raise StoreError(f"{self.state_path} must contain a JSON object keyed by stream key")

        state = {}
        for stream_key, entry in data.items():
            if not isinstance(entry, dict):
                raise StoreError(f"{self.state_path}: entry {stream_key!r} must be an object")
            # JSON has no tuples, so the release ids come back as a list.
            if isinstance(entry.get("seen_release_ids"), list):
                entry = {**entry, "seen_release_ids": tuple(entry["seen_release_ids"])}
            state[stream_key] = _to_record(StreamState, entry, f"{self.state_path}: {stream_key!r}")
        return state

    def save_state(self, state: dict[str, StreamState]) -> None:
        """Replace ``state.json`` with ``state``, atomically.

        Call this *after* appending the run's events and polls (see the
        module docstring for why the order matters).
        """
        data = {key: dataclasses.asdict(value) for key, value in sorted(state.items())}
        # Indented so the file is easy to read and inspect by hand.
        _write_atomic(self.state_path, json.dumps(data, indent=2) + "\n")

    # -- events.jsonl -------------------------------------------------------

    def append_events(self, events: Iterable[ChangeEvent]) -> None:
        """Add ``events`` to the end of ``events.jsonl``."""
        _append_jsonl(self.events_path, events)

    def load_events(self) -> list[ChangeEvent]:
        """Return every event in ``events.jsonl``, oldest first."""
        return _read_jsonl(self.events_path, ChangeEvent)

    def load_event_ids(self) -> set[str]:
        """Return the ids of all recorded events, used to skip duplicates."""
        return {event.event_id for event in self.load_events()}

    # -- polls.jsonl --------------------------------------------------------

    def append_polls(self, polls: Iterable[PollRecord]) -> None:
        """Add ``polls`` to the end of ``polls.jsonl``."""
        _append_jsonl(self.polls_path, polls)

    def load_polls(self) -> list[PollRecord]:
        """Return every poll record in ``polls.jsonl``, oldest first."""
        return _read_jsonl(self.polls_path, PollRecord)

    # -- manifest_state.json and manifests/ ---------------------------------

    def load_manifest_state(self) -> ManifestState:
        """Return what ``manifest`` processed so far; empty on its first run.

        Raises:
            StoreError: If the file exists but is unreadable or malformed.
                Starting over would hand every document to ingestion again.
        """
        empty = ManifestState(streams={}, documents={})
        if not self.manifest_state_path.exists():
            return empty
        where = str(self.manifest_state_path)
        try:
            data = json.loads(self.manifest_state_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as error:
            raise StoreError(f"{where} is not valid JSON ({error}). Fix or restore it.") from None
        if not isinstance(data, dict) or set(data) != {"streams", "documents"}:
            raise StoreError(f'{where} must be an object with exactly the keys "streams" and "documents"')
        if not isinstance(data["streams"], dict) or not isinstance(data["documents"], dict):
            raise StoreError(f'{where}: "streams" and "documents" must be objects')
        return ManifestState(
            streams={key: _to_record(StreamProgress, _as_dict(value, where, key), f"{where}: {key!r}")
                     for key, value in data["streams"].items()},
            documents={key: _to_record(DocumentVersion, _as_dict(value, where, key), f"{where}: {key!r}")
                       for key, value in data["documents"].items()},
        )

    def save_manifest_state(self, state: ManifestState) -> None:
        """Replace ``manifest_state.json`` atomically.

        Call this *after* writing the run's manifest file: if a crash comes in
        between, the next run writes the same entries again, which ingestion
        tolerates (it identifies documents by content). The other order could
        record documents as handed over when no manifest contains them.
        """
        data = {
            "streams": {key: dataclasses.asdict(value) for key, value in sorted(state.streams.items())},
            "documents": {key: dataclasses.asdict(value) for key, value in sorted(state.documents.items())},
        }
        _write_atomic(self.manifest_state_path, json.dumps(data, indent=2) + "\n")

    def write_manifest(self, entries: list[ManifestEntry], created_at: str) -> Path:
        """Write ``entries`` as a new manifest file and return its path.

        The file is a JSON list, the format ``ingest.py --manifest`` reads,
        named after ``created_at`` (``2026-10-17T200500Z.json``). It is written
        atomically, so ingestion never sees a half-written file, and never
        overwrites an earlier manifest: a name already taken gets ``-2``,
        ``-3``, ...
        """
        stem = created_at.replace(":", "")
        path = self.manifests_dir / f"{stem}.json"
        counter = 2
        while path.exists():
            path = self.manifests_dir / f"{stem}-{counter}.json"
            counter += 1
        data = [dataclasses.asdict(entry) for entry in entries]
        _write_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
        return path

    # -- outbox/ ------------------------------------------------------------

    def write_outbox(self, repository: str, envelope: dict[str, Any]) -> Path:
        """Write one message for the hosted analysis worker and return its path.

        The message is ``{"repository": "owner/name", "envelope": {...}}``.
        It is written atomically, so the worker never reads half a file, and
        named after the event and repository, so writing the same delivery
        again (after a crash before it was recorded) replaces it instead of
        queueing a duplicate.
        """
        event_id = envelope["event"]["event_id"]
        path = self.outbox_dir / f"{event_id}.{repository.replace('/', '__')}.json"
        message = {"repository": repository, "envelope": envelope}
        _write_atomic(path, json.dumps(message, indent=2, ensure_ascii=False) + "\n")
        return path

    def write_onboarding(self, repository: str, onboarding: dict[str, Any], *, key: str | None = None) -> Path:
        """Queue the onboarding analysis of a newly connected repository; return its path.

        The message is ``{"repository": "owner/name", "onboarding": {...}}``:
        no upstream event, but the packages the repository is behind on (see
        ``installations.onboarding_packages``). One file per repository, so
        reconnecting replaces a queued one instead of adding another.

        With ``key`` (an integration such as ``stripe``), the message is the
        review of one package a push just *added*, in its own file
        ``onboarding.<owner>__<name>+<key>.json``: it must not replace a
        queued full review, and the worker gives it the package's own branch
        and issue. ``+`` can't appear in a GitHub repository name, so the
        file names of two repositories never collide.
        """
        suffix = f"+{key}" if key else ""
        path = self.outbox_dir / f"onboarding.{repository.replace('/', '__')}{suffix}.json"
        message = {"repository": repository, "onboarding": onboarding}
        _write_atomic(path, json.dumps(message, indent=2, ensure_ascii=False) + "\n")
        return path

    def last_review_request(self, repository: str) -> float | None:
        """When the repository's latest onboarding review was queued (a Unix time), or ``None``.

        The onboarding message's file time: still waiting in the outbox, or
        moved to ``done/`` or ``failed/`` by the worker (moving keeps the
        time). Used for the on-demand review's cooldown.
        """
        name = f"onboarding.{repository.replace('/', '__')}.json"
        times = [
            path.stat().st_mtime
            for path in (self.outbox_dir / name, self.outbox_dir / "done" / name, self.outbox_dir / "failed" / name)
            if path.exists()
        ]
        return max(times, default=None)

    # -- notified.txt -------------------------------------------------------

    def load_notified(self) -> set[tuple[str, str]]:
        """Return the ``(event_id, repository)`` pairs already delivered.

        A plain text ledger, like ``ingested_manifests.txt``, so a person can
        read it or remove a line to send an event again. Blank lines and an
        incomplete last line (an interrupted append) are skipped.
        """
        if not self.notified_path.exists():
            return set()
        pairs = set()
        for line in self.notified_path.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2:
                pairs.add((parts[0], parts[1]))
        return pairs

    def append_notified(self, event_id: str, repository: str) -> None:
        """Record one delivery. Call it right after GitHub accepted the dispatch.

        Recording each delivery as it happens, rather than at the end of the
        run, means a crash part-way through re-sends at most the one event
        that was in flight; receivers can recognise it by its ``event_id``.
        """
        self.notified_path.parent.mkdir(parents=True, exist_ok=True)
        prefix = "" if _ends_with_newline_or_empty(self.notified_path) else "\n"
        with self.notified_path.open("a", encoding="utf-8") as file:
            file.write(f"{prefix}{event_id} {repository}\n")
            file.flush()
            os.fsync(file.fileno())


# -- helpers -----------------------------------------------------------------


def _write_atomic(path: Path, text: str) -> None:
    """Replace the file at ``path`` with ``text`` so it is never half-written.

    Steps: write to ``<name>.tmp`` in the same folder, force it onto the disk
    with ``fsync``, then ``os.replace`` it over the real file. The rename is
    a single step for the operating system, so a reader sees either the whole
    old file or the whole new one. It must be the same folder because a
    rename is only atomic within one filesystem.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("w", encoding="utf-8") as file:
        file.write(text)
        file.flush()
        os.fsync(file.fileno())
    os.replace(temporary, path)


def _append_jsonl(path: Path, records: Iterable[Any]) -> None:
    """Append each dataclass in ``records`` to ``path`` as one JSON line."""
    lines = [json.dumps(dataclasses.asdict(record), ensure_ascii=False) + "\n" for record in records]
    if not lines:
        return
    path.parent.mkdir(parents=True, exist_ok=True)

    # If an earlier append was interrupted, the file ends mid-line. Start a
    # new line so the new record isn't glued onto the incomplete fragment.
    prefix = "" if _ends_with_newline_or_empty(path) else "\n"

    with path.open("a", encoding="utf-8") as file:
        # One write call for all lines keeps the window for interruption small.
        file.write(prefix + "".join(lines))
        file.flush()
        os.fsync(file.fileno())


def _ends_with_newline_or_empty(path: Path) -> bool:
    """True if ``path`` is missing, empty, or its last byte is a newline."""
    if not path.exists() or path.stat().st_size == 0:
        return True
    with path.open("rb") as file:
        file.seek(-1, os.SEEK_END)
        return file.read(1) == b"\n"


def _read_jsonl(path: Path, record_type: type[Record]) -> list[Record]:  # noqa: UP047
    """Read ``path`` and convert each line to ``record_type``.

    An unreadable *last* line can only come from an interrupted append, so
    it is skipped with a warning; that change will be detected again because
    the interrupted run never saved its state. An unreadable line anywhere
    else cannot come from a crash, so it raises ``StoreError``.
    """
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    last_index = max((i for i, line in enumerate(lines) if line.strip()), default=-1)

    records = []
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        where = f"{path}, line {index + 1}"
        try:
            data = json.loads(line)
        except json.JSONDecodeError:
            if index == last_index:
                logger.warning("Skipped incomplete last line in %s (likely an interrupted write)", where)
                continue
            raise StoreError(f"{where} is not valid JSON") from None
        if not isinstance(data, dict):
            raise StoreError(f"{where} must be a JSON object")
        records.append(_to_record(record_type, data, where))
    return records


def _as_dict(value: Any, where: str, key: str) -> dict:
    if not isinstance(value, dict):
        raise StoreError(f"{where}: entry {key!r} must be an object")
    return value


def _to_record(record_type: type, data: dict, where: str) -> Any:
    """Build ``record_type`` from ``data``, turning field mismatches into ``StoreError``.

    A dataclass constructor rejects unknown and missing fields with a
    ``TypeError``; this adds which file and line the bad data came from.
    """
    try:
        return record_type(**data)
    except TypeError as error:
        raise StoreError(f"{where} does not match {record_type.__name__}: {error}") from None
