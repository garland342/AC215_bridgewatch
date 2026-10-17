"""Tests for loading and validating the source registry.

Each invalid-registry test writes a small ``sources.json`` to a temporary
directory and checks that ``load_sources`` rejects it with a helpful message.
"""

import copy
import json

import pytest

from bridgewatch_monitor.models import Source, Stream
from bridgewatch_monitor.registry import RegistryError, load_sources

# A minimal valid registry; each invalid test copies it and breaks one thing.
VALID = {
    "sources": [
        {
            "id": "example-spec",
            "integration": "example",
            "source_kind": "openapi_spec",
            "repository": "example/openapi",
            "streams": [
                {"type": "commits", "path": "spec/openapi.json"},
                {"type": "releases"},
            ],
        }
    ]
}


def write_registry(tmp_path, data):
    """Write ``data`` as JSON to a temporary sources.json and return its path."""
    path = tmp_path / "sources.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_real_registry_loads():
    """The committed monitor/sources.json must always be valid."""
    sources = load_sources()
    assert [s.id for s in sources] == [
        "stripe-openapi",
        "github-rest-api",
        "twilio-oai",
        "openai-python",
    ]
    # Five streams in total: two for Stripe, one for each other source.
    assert sum(len(s.streams) for s in sources) == 5


def test_valid_registry_is_parsed_into_dataclasses(tmp_path):
    (source,) = load_sources(write_registry(tmp_path, VALID))
    assert source == Source(
        id="example-spec",
        integration="example",
        source_kind="openapi_spec",
        repository="example/openapi",
        streams=(Stream(type="commits", path="spec/openapi.json"), Stream(type="releases")),
    )


def test_stream_keys():
    source = Source(
        id="stripe-openapi",
        integration="stripe",
        source_kind="openapi_spec",
        repository="stripe/openapi",
        streams=(),
    )
    assert (
        source.stream_key(Stream(type="commits", path="latest/openapi.spec3.json"))
        == "stripe-openapi:commits:latest/openapi.spec3.json"
    )
    assert source.stream_key(Stream(type="releases")) == "stripe-openapi:releases"


def test_missing_file(tmp_path):
    with pytest.raises(RegistryError, match="not found"):
        load_sources(tmp_path / "missing.json")


def test_invalid_json(tmp_path):
    path = tmp_path / "sources.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(RegistryError, match="not valid JSON"):
        load_sources(path)


def _broken(change):
    """Return a deep copy of VALID with ``change`` applied to its first source."""
    data = copy.deepcopy(VALID)
    change(data["sources"][0])
    return data


@pytest.mark.parametrize(
    ("change", "message"),
    [
        # Typos in key names are rejected instead of silently ignored.
        (lambda s: s.update(repo="x/y"), r"unknown keys \['repo'\]"),
        (lambda s: s["streams"][0].update(pth="a"), r"streams\[0\]: unknown keys \['pth'\]"),
        # Required fields.
        (lambda s: s.pop("integration"), "'integration' is required"),
        (lambda s: s.update(id=""), "'id' is required"),
        # Value formats.
        (lambda s: s.update(id="Stripe_OpenAPI"), "lowercase letters"),
        (lambda s: s.update(repository="stripe"), "owner/name"),
        (lambda s: s.update(source_kind="spec"), "source_kind 'spec' must be one of"),
        (lambda s: s.update(notes=""), "'notes' must be a non-empty string"),
        # Streams.
        (lambda s: s.update(streams=[]), "non-empty list"),
        (lambda s: s["streams"][0].update(type="tags"), "type 'tags' must be one of"),
        (lambda s: s["streams"][0].pop("path"), "commits streams require a 'path'"),
        (lambda s: s["streams"][1].update(path="x"), "releases streams must not have a 'path'"),
        (lambda s: s["streams"][0].update(path="/spec"), "must not start or end with '/'"),
        (lambda s: s["streams"].append({"type": "releases"}), "duplicate streams"),
    ],
)
def test_invalid_entries_are_rejected(tmp_path, change, message):
    with pytest.raises(RegistryError, match=message):
        load_sources(write_registry(tmp_path, _broken(change)))


def test_error_names_the_entry(tmp_path):
    """Errors point at the exact entry so they are easy to fix."""
    data = _broken(lambda s: s["streams"][0].pop("path"))
    with pytest.raises(RegistryError, match=r"^sources\[0\]\.streams\[0\]:"):
        load_sources(write_registry(tmp_path, data))


def test_duplicate_source_ids(tmp_path):
    data = copy.deepcopy(VALID)
    data["sources"].append(copy.deepcopy(data["sources"][0]))
    with pytest.raises(RegistryError, match="Duplicate source id"):
        load_sources(write_registry(tmp_path, data))


def test_top_level_must_be_sources_object(tmp_path):
    with pytest.raises(RegistryError, match='exactly one key, "sources"'):
        load_sources(write_registry(tmp_path, [VALID["sources"][0]]))
