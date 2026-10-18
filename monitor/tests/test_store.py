"""Tests for reading and writing the data folder.

Every test gets its own empty folder from pytest's ``tmp_path``, so tests never
touch the real ``monitor/data/``.
"""

import dataclasses
import json
import logging

import pytest

from bridgewatch_monitor import store as store_module
from bridgewatch_monitor.models import (
    ChangeEvent,
    DocumentVersion,
    ManifestEntry,
    ManifestState,
    PollRecord,
    StreamProgress,
    StreamState,
)
from bridgewatch_monitor.store import DEFAULT_DATA_DIR, Store, StoreError


def make_event(ref="969d8c30", event_id=None):
    """Return a sample ChangeEvent; only ``ref``/``event_id`` vary between tests."""
    return ChangeEvent(
        event_id=event_id or f"id-{ref}",
        source_id="stripe-openapi",
        integration="stripe",
        source_kind="openapi_spec",
        repository="stripe/openapi",
        stream="commits",
        path="latest/openapi.spec3.json",
        ref=ref,
        title="Update OpenAPI for 2026-09-30.endive",
        occurred_at="2026-09-30T00:25:06Z",
        detected_at="2026-10-17T15:30:00Z",
        url=f"https://github.com/stripe/openapi/commit/{ref}",
        prerelease=None,
    )


def make_poll(status=304):
    return PollRecord(
        checked_at="2026-10-17T15:30:00Z",
        stream_key="stripe-openapi:commits:latest/openapi.spec3.json",
        status=status,
        new_events=0,
        bytes=0,
        duration_ms=112,
        ratelimit_remaining=4987,
        baseline=False,
        gap=False,
        error=None,
    )


SAMPLE_STATE = {
    "stripe-openapi:commits:latest/openapi.spec3.json": StreamState(
        etag='W/"e3d2fb3f"',
        last_sha="969d8c30",
        last_checked_at="2026-10-17T15:30:00Z",
        last_changed_at="2026-09-30T00:25:06Z",
    ),
    "openai-python:releases": StreamState(
        etag='W/"f3e5e0c0"',
        seen_release_ids=(123, 122, 121),
        last_checked_at="2026-10-17T15:30:00Z",
        last_changed_at="2026-10-17T00:29:04Z",
    ),
}


# -- data folder location ----------------------------------------------------


def test_default_data_dir(monkeypatch):
    monkeypatch.delenv("MONITOR_DATA_DIR", raising=False)
    assert Store().data_dir == DEFAULT_DATA_DIR


def test_data_dir_override(monkeypatch, tmp_path):
    """MONITOR_DATA_DIR changes where the files live (e.g. a Docker volume)."""
    monkeypatch.setenv("MONITOR_DATA_DIR", str(tmp_path / "volume"))
    assert Store().state_path == tmp_path / "volume" / "state.json"


# -- first run: nothing exists yet ---------------------------------------------


def test_empty_folder_reads_as_first_run(tmp_path):
    store = Store(tmp_path / "data")
    assert store.load_state() == {}
    assert store.load_events() == []
    assert store.load_event_ids() == set()
    assert store.load_polls() == []


def test_folder_created_on_first_write(tmp_path):
    store = Store(tmp_path / "new" / "data")
    store.save_state(SAMPLE_STATE)
    assert store.state_path.exists()


# -- state.json ----------------------------------------------------------------


def test_state_round_trip(tmp_path):
    """What is saved is what comes back, including tuples (stored as JSON lists)."""
    store = Store(tmp_path)
    store.save_state(SAMPLE_STATE)
    assert store.load_state() == SAMPLE_STATE


def test_state_file_is_readable_json(tmp_path):
    store = Store(tmp_path)
    store.save_state(SAMPLE_STATE)
    data = json.loads(store.state_path.read_text())
    assert data["openai-python:releases"]["seen_release_ids"] == [123, 122, 121]


def test_save_state_leaves_no_temporary_file(tmp_path):
    store = Store(tmp_path)
    store.save_state(SAMPLE_STATE)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


def test_interrupted_save_keeps_old_state(tmp_path, monkeypatch):
    """If the final rename never happens, the previous state.json is untouched."""
    store = Store(tmp_path)
    store.save_state(SAMPLE_STATE)

    def crash(*args):
        raise OSError("simulated crash before rename")

    monkeypatch.setattr(store_module.os, "replace", crash)
    with pytest.raises(OSError):
        store.save_state({})
    assert store.load_state() == SAMPLE_STATE


def test_corrupt_state_stops_with_clear_error(tmp_path):
    store = Store(tmp_path)
    store.state_path.write_text('{"broken": ', encoding="utf-8")
    with pytest.raises(StoreError, match="not valid JSON.*re-baseline"):
        store.load_state()


def test_state_with_unknown_field_is_rejected(tmp_path):
    store = Store(tmp_path)
    store.state_path.write_text(json.dumps({"s:releases": {"etagg": "x"}}), encoding="utf-8")
    with pytest.raises(StoreError, match="does not match StreamState"):
        store.load_state()


# -- events.jsonl and polls.jsonl ------------------------------------------------


def test_events_round_trip_and_accumulate(tmp_path):
    store = Store(tmp_path)
    store.append_events([make_event("aaa")])
    store.append_events([make_event("bbb"), make_event("ccc")])
    assert [e.ref for e in store.load_events()] == ["aaa", "bbb", "ccc"]
    assert store.load_event_ids() == {"id-aaa", "id-bbb", "id-ccc"}


def test_polls_round_trip(tmp_path):
    store = Store(tmp_path)
    store.append_polls([make_poll(304), make_poll(200)])
    assert [p.status for p in store.load_polls()] == [304, 200]


def test_appending_nothing_creates_no_file(tmp_path):
    store = Store(tmp_path)
    store.append_events([])
    assert not store.events_path.exists()


def test_each_record_is_one_line(tmp_path):
    store = Store(tmp_path)
    store.append_events([make_event("aaa"), make_event("bbb")])
    assert len(store.events_path.read_text().splitlines()) == 2


def test_incomplete_last_line_is_skipped_with_warning(tmp_path, caplog):
    """An interrupted append leaves a fragment at the end; readers skip it."""
    store = Store(tmp_path)
    store.append_events([make_event("aaa")])
    with store.events_path.open("a") as file:
        file.write('{"event_id": "e5f6", "source_id": "twil')

    with caplog.at_level(logging.WARNING):
        events = store.load_events()
    assert [e.ref for e in events] == ["aaa"]
    assert "incomplete last line" in caplog.text


def test_append_after_fragment_starts_a_new_line(tmp_path):
    """The next record must not be glued onto the fragment."""
    store = Store(tmp_path)
    store.append_events([make_event("aaa")])
    with store.events_path.open("a") as file:
        file.write('{"event_id": "e5f6", "source_id": "twil')
    store.append_events([make_event("bbb")])

    # Now the fragment is a middle line, which load_events rejects; check the
    # raw lines instead: the fragment and the new record are on separate lines.
    lines = store.events_path.read_text().splitlines()
    assert lines[1] == '{"event_id": "e5f6", "source_id": "twil'
    assert json.loads(lines[2])["ref"] == "bbb"


def test_unreadable_middle_line_is_an_error(tmp_path):
    """A crash only damages the last line, so a bad middle line means real corruption."""
    store = Store(tmp_path)
    store.append_events([make_event("aaa")])
    with store.events_path.open("a") as file:
        file.write("not json\n")
    store.append_events([make_event("bbb")])
    with pytest.raises(StoreError, match="line 2 is not valid JSON"):
        store.load_events()


def test_line_with_wrong_fields_names_file_and_line(tmp_path):
    store = Store(tmp_path)
    store.events_path.write_text('{"event_id": "x", "ocurred_at": "2026"}\n', encoding="utf-8")
    with pytest.raises(StoreError, match=r"line 1 does not match ChangeEvent"):
        store.load_events()


def test_events_written_before_origin_existed_load_as_check(tmp_path):
    """Lines from before the origin field was added must still load, as live checks."""
    store = Store(tmp_path)
    old_line = {key: value for key, value in dataclasses.asdict(make_event()).items() if key != "origin"}
    store.events_path.write_text(json.dumps(old_line) + "\n")

    [event] = store.load_events()
    assert event.origin == "check"


def test_backfill_origin_round_trips(tmp_path):
    store = Store(tmp_path)
    event = dataclasses.replace(make_event(), origin="backfill")
    store.append_events([event])
    assert store.load_events() == [event]


# -- manifest_state.json and manifests/ ----------------------------------------


def sample_manifest_state():
    return ManifestState(
        streams={"twilio-oai:releases": StreamProgress("e1", "2026-10-12T09:00:00Z")},
        documents={"twilio/twilio-oai:CHANGES.md": DocumentVersion("blob1", "d977514296", "2026-10-12T09:00:00Z")},
    )


def test_manifest_state_starts_empty_and_round_trips(tmp_path):
    store = Store(tmp_path)
    assert store.load_manifest_state() == ManifestState(streams={}, documents={})
    store.save_manifest_state(sample_manifest_state())
    assert store.load_manifest_state() == sample_manifest_state()


def test_corrupt_manifest_state_stops_with_clear_error(tmp_path):
    store = Store(tmp_path)
    store.manifest_state_path.write_text("{oops")
    with pytest.raises(StoreError, match="manifest_state.json is not valid JSON"):
        store.load_manifest_state()


def test_manifest_state_with_wrong_shape_is_rejected(tmp_path):
    store = Store(tmp_path)
    store.manifest_state_path.write_text(json.dumps({"streams": {}}))
    with pytest.raises(StoreError, match='exactly the keys "streams" and "documents"'):
        store.load_manifest_state()


def sample_entry(path="CHANGES.md"):
    return ManifestEntry(
        source_type="external", provider="twilio", title=f"twilio/twilio-oai: {path} (2.10.0, 2026-10-12)",
        source_uri=f"https://raw.githubusercontent.com/twilio/twilio-oai/d977514296/{path}",
        api_version=None, sdk_version="2.10.0", symbol=None, integration="twilio", source_kind="openapi_spec",
        repository="twilio/twilio-oai", path=path, commit_sha="d977514296", committed_at="2026-10-12T09:00:00Z",
        change_event_id="e1", document_key=f"twilio/twilio-oai:{path}", blob_sha="blob1", format="markdown",
    )


def test_write_manifest_writes_a_json_list_for_ingestion(tmp_path):
    store = Store(tmp_path)
    path = store.write_manifest([sample_entry(), sample_entry("UPGRADE.md")], "2026-10-17T20:05:00Z")

    assert path == tmp_path / "manifests" / "2026-10-17T200500Z.json"  # no ':' in file names
    data = json.loads(path.read_text())
    assert isinstance(data, list) and len(data) == 2
    assert data[0]["source_uri"].endswith("/CHANGES.md")


def test_write_manifest_never_overwrites(tmp_path):
    store = Store(tmp_path)
    first = store.write_manifest([sample_entry()], "2026-10-17T20:05:00Z")
    second = store.write_manifest([sample_entry("UPGRADE.md")], "2026-10-17T20:05:00Z")
    assert first.name == "2026-10-17T200500Z.json"
    assert second.name == "2026-10-17T200500Z-2.json"
    assert json.loads(first.read_text())[0]["path"] == "CHANGES.md"
