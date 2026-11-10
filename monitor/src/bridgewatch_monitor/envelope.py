"""Build the change event envelope the agent receives (contract version 1).

An envelope is what the monitor hands the agent for one upstream change: the
``ChangeEvent`` exactly as recorded in ``events.jsonl``, plus the document
versions the manifests recorded for it (entries whose ``change_event_id`` is
the event's id), as pinned evidence. The format is defined, independently of
this code, in ``contracts/change_event.v1.schema.json`` and explained in
``contracts/README.md``; tests check that what this module builds matches it.

The monitor assembles the envelope, rather than the agent reading
``events.jsonl`` and ``manifests/`` itself, so the agent depends only on the
contract and never on the monitor's file layout.

Delivery is up to the caller. Today that is a pipe:
``bridgewatch-monitor envelope <event_id> | bridgewatch-agent-handle-event -``.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any

from bridgewatch_monitor.models import ChangeEvent
from bridgewatch_monitor.store import Store

CONTRACT_VERSION = "1"

# The manifest entry fields an EvidenceDocument carries, in schema order. The
# rest of a manifest entry (blob_sha, symbol, source_type, ...) is for
# ingestion, not evidence.
EVIDENCE_FIELDS = (
    "document_key",
    "title",
    "provider",
    "format",
    "path",
    "source_uri",
    "commit_sha",
    "committed_at",
    "sdk_version",
    "api_version",
)

# Shortest event id prefix accepted, like a short git commit hash. Long
# enough that a prefix is practically never ambiguous among a few thousand
# events.
MIN_PREFIX = 8


class EnvelopeError(Exception):
    """The requested event cannot be put in an envelope (message says why)."""


def build_envelope(event_id: str, store: Store) -> dict[str, Any]:
    """Return the version-1 envelope for one event, as JSON-ready data.

    Args:
        event_id: The full 64-character id, or a unique prefix of at least
            ``MIN_PREFIX`` characters.
        store: The monitor's data folder.

    Raises:
        EnvelopeError: The id is too short, unknown or ambiguous, or the event
            is a backfilled one. History is reconstructed for research and
            must never start agent work.
    """
    event = find_event(event_id, store)
    if event.origin != "check":
        raise EnvelopeError(
            f"event {event.event_id[:12]} has origin {event.origin!r}; only events noticed by a live "
            "check can be sent to the agent (backfilled history never triggers agent work)"
        )
    return {
        "contract_version": CONTRACT_VERSION,
        "event": dataclasses.asdict(event),
        "documents": evidence_documents(event.event_id, store),
    }


def find_event(event_id: str, store: Store) -> ChangeEvent:
    """Find one event by its full id or a unique prefix of it.

    Raises:
        EnvelopeError: Too short a prefix, no match, or several matches.
    """
    wanted = event_id.strip().lower()
    if len(wanted) < MIN_PREFIX:
        raise EnvelopeError(f"event id {event_id!r} is too short; give at least {MIN_PREFIX} characters")
    matches = [event for event in store.load_events() if event.event_id.startswith(wanted)]
    # events.jsonl skips repeated detections, but the same id could appear in
    # a hand-merged file; one event is one event.
    unique = {event.event_id: event for event in matches}
    if not unique:
        raise EnvelopeError(f"no event with id {event_id!r} in {store.events_path}")
    if len(unique) > 1:
        raise EnvelopeError(f"event id prefix {event_id!r} matches {len(unique)} events; give more characters")
    return next(iter(unique.values()))


def evidence_documents(event_id: str, store: Store) -> list[dict[str, Any]]:
    """Collect the document versions the manifests recorded for ``event_id``.

    Manifest files are read oldest first (their names are UTC timestamps). A
    version listed in more than one manifest, which happens when ingestion of
    a manifest is retried by hand, appears once. Unreadable manifest files are
    skipped: evidence is helpful, not required, so a damaged file must not
    stop the envelope.
    """
    documents: dict[tuple[str, str], dict[str, Any]] = {}
    for path in sorted(store.manifests_dir.glob("*.json")):
        try:
            entries = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("change_event_id") != event_id:
                continue
            key = (entry.get("document_key", ""), entry.get("commit_sha", ""))
            documents.setdefault(key, {field: entry.get(field) for field in EVIDENCE_FIELDS})
    return list(documents.values())
