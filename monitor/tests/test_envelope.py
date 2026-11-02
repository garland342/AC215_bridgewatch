"""Tests for the change event envelope (contracts/change_event.v1.schema.json).

Two kinds of test: behaviour of ``build_envelope`` and the ``envelope``
command, and contract checks that keep this code, the schema and the shared
examples in ``contracts/examples/`` from drifting apart. The agent's tests
validate the same examples against the same schema.
"""

import dataclasses
import hashlib
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from bridgewatch_monitor.cli import main
from bridgewatch_monitor.envelope import EVIDENCE_FIELDS, EnvelopeError, build_envelope
from bridgewatch_monitor.models import ChangeEvent, ManifestEntry
from bridgewatch_monitor.store import Store

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"
SCHEMA = json.loads((CONTRACTS / "change_event.v1.schema.json").read_text(encoding="utf-8"))
VALIDATOR = Draft202012Validator(SCHEMA)
EXAMPLES = sorted((CONTRACTS / "examples").glob("*.json"))


def event_id(ref):
    return hashlib.sha256(f"openai-python:releases\n{ref}".encode()).hexdigest()


def release_event(ref="v3.42.0", origin="check", **overrides):
    values = dict(
        event_id=event_id(ref),
        source_id="openai-python",
        integration="openai",
        source_kind="sdk_source",
        repository="openai/openai-python",
        stream="releases",
        path=None,
        ref=ref,
        title=ref,
        occurred_at="2026-10-31T00:26:41Z",
        detected_at="2026-10-31T06:00:06Z",
        url=f"https://github.com/openai/openai-python/releases/tag/{ref}",
        prerelease=False,
        origin=origin,
    )
    return ChangeEvent(**{**values, **overrides})


def changelog_entry(event, sha="0dcd904bc2fed26c737d9740bca5f6b0ecc4cb7f"):
    version = event.ref.lstrip("v")
    return ManifestEntry(
        source_type="external",
        provider="openai",
        title=f"openai/openai-python: CHANGELOG.md (v{version}, 2026-10-31)",
        source_uri=f"https://raw.githubusercontent.com/openai/openai-python/{sha}/CHANGELOG.md",
        api_version=None,
        sdk_version=version,
        symbol=None,
        integration="openai",
        source_kind="sdk_source",
        repository="openai/openai-python",
        path="CHANGELOG.md",
        commit_sha=sha,
        committed_at="2026-10-31T00:26:41Z",
        change_event_id=event.event_id,
        document_key="openai/openai-python:CHANGELOG.md",
        blob_sha="b" * 40,
        format="markdown",
    )


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path)


def assert_valid(envelope):
    errors = [error.message for error in VALIDATOR.iter_errors(envelope)]
    assert errors == []


# -- build_envelope ------------------------------------------------------------


def test_envelope_has_the_event_and_only_its_documents(store):
    wanted, other = release_event("v3.42.0"), release_event("v3.41.0")
    store.append_events([other, wanted])
    store.write_manifest([changelog_entry(other, sha="1" * 40), changelog_entry(wanted)], "2026-10-31T17:58:30Z")

    envelope = build_envelope(wanted.event_id, store)

    assert envelope["contract_version"] == "1"
    assert envelope["event"] == dataclasses.asdict(wanted)
    (document,) = envelope["documents"]
    assert document["sdk_version"] == "3.42.0" and document["commit_sha"] == "0dcd904bc2fed26c737d9740bca5f6b0ecc4cb7f"
    assert list(document) == list(EVIDENCE_FIELDS)  # blob_sha, symbol etc. are left out
    assert_valid(envelope)


def test_event_without_documents_has_an_empty_list(store):
    event = release_event()
    store.append_events([event])
    envelope = build_envelope(event.event_id, store)
    assert envelope["documents"] == []
    assert_valid(envelope)


def test_document_listed_in_two_manifests_appears_once_and_bad_files_are_skipped(store):
    event = release_event()
    store.append_events([event])
    store.write_manifest([changelog_entry(event)], "2026-10-31T17:58:30Z")
    store.write_manifest([changelog_entry(event)], "2026-10-31T18:58:30Z")
    (store.manifests_dir / "2026-10-31T190000Z.json").write_text("{not json", encoding="utf-8")
    assert len(build_envelope(event.event_id, store)["documents"]) == 1


def test_unique_prefix_finds_the_event(store):
    event = release_event()
    store.append_events([event])
    assert build_envelope(event.event_id[:8].upper(), store)["event"]["ref"] == "v3.42.0"


@pytest.mark.parametrize("given, message", [
    ("f39c4c3", "too short"),
    ("0" * 64, "no event"),
])
def test_unknown_or_too_short_ids_are_refused(store, given, message):
    store.append_events([release_event()])
    with pytest.raises(EnvelopeError, match=message):
        build_envelope(given, store)


def test_ambiguous_prefix_is_refused(store):
    first = release_event("v1", event_id="abcdef01" + "1" * 56)
    second = release_event("v2", event_id="abcdef01" + "2" * 56)
    store.append_events([first, second])
    with pytest.raises(EnvelopeError, match="matches 2 events"):
        build_envelope("abcdef01", store)


def test_backfilled_events_never_reach_the_agent(store):
    event = release_event(origin="backfill")
    store.append_events([event])
    with pytest.raises(EnvelopeError, match="backfill"):
        build_envelope(event.event_id, store)


# -- the envelope command --------------------------------------------------------


def test_command_prints_the_envelope_as_json(store, capsys):
    event = release_event()
    store.append_events([event])
    assert main(["envelope", event.event_id[:12], "--data-dir", str(store.data_dir)]) == 0
    assert json.loads(capsys.readouterr().out)["event"]["event_id"] == event.event_id


def test_command_reports_problems_on_stderr_with_exit_1(store, capsys):
    store.append_events([release_event()])
    assert main(["envelope", "0" * 12, "--data-dir", str(store.data_dir)]) == 1
    captured = capsys.readouterr()
    assert captured.out == "" and "no event" in captured.err


# -- contract checks ---------------------------------------------------------------


def test_schema_is_a_valid_json_schema():
    Draft202012Validator.check_schema(SCHEMA)


def test_schema_change_event_matches_the_dataclass():
    # If ChangeEvent gains or loses a field, the contract must change with it.
    definition = SCHEMA["$defs"]["ChangeEvent"]
    fields = [field.name for field in dataclasses.fields(ChangeEvent)]
    assert list(definition["properties"]) == fields
    assert definition["required"] == fields


def test_schema_evidence_document_matches_what_the_monitor_sends():
    definition = SCHEMA["$defs"]["EvidenceDocument"]
    assert list(definition["properties"]) == list(EVIDENCE_FIELDS) == definition["required"]
    assert set(EVIDENCE_FIELDS) <= {field.name for field in dataclasses.fields(ManifestEntry)}


@pytest.mark.parametrize("change, problem", [
    ({"prerelease": True, "stream": "commits", "path": "x"}, "commits event marked prerelease"),
    ({"path": "CHANGELOG.md"}, "release with a path"),
    ({"origin": "manual"}, "unknown origin"),
    ({"event_id": "short"}, "malformed id"),
])
def test_schema_rejects_inconsistent_events(change, problem):
    envelope = {"contract_version": "1", "event": {**dataclasses.asdict(release_event()), **change}, "documents": []}
    assert list(VALIDATOR.iter_errors(envelope)), problem


def test_schema_rejects_other_contract_versions():
    envelope = {"contract_version": "2", "event": dataclasses.asdict(release_event()), "documents": []}
    assert list(VALIDATOR.iter_errors(envelope))


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda path: path.name)
def test_shared_examples_follow_the_contract(path):
    envelope = json.loads(path.read_text(encoding="utf-8"))
    assert_valid(envelope)
    assert envelope["event"]["origin"] == "check"


def test_there_are_shared_examples():
    assert len(EXAMPLES) >= 2
