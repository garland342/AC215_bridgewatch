"""Tests for loading and validating the source registry.

Each invalid-registry test writes a small ``sources.json`` to a temporary
directory and checks that ``load_sources`` rejects it with a helpful message.
"""

import copy
import json

import pytest

from bridgewatch_monitor.models import DocumentRule, Package, Source, Stream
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
    assert [s.id for s in sources][:4] == ["stripe-openapi", "github-rest-api", "twilio-oai", "openai-python"]
    # The API specs are evidence only; every package source notifies.
    assert {s.id for s in sources if not s.notify} == {"stripe-openapi", "github-rest-api", "twilio-oai"}
    notifying = [s for s in sources if s.notify]
    assert len(notifying) == 20
    # One integration per package: two SDKs sharing a name would compare
    # one SDK's release with the other's pin.
    assert len({s.integration for s in notifying}) == 20
    assert all(s.packages for s in notifying)


def test_notify_and_tag_prefix_are_parsed(tmp_path):
    data = {"sources": [{
        "id": "mono", "integration": "mono", "source_kind": "sdk_source", "repository": "o/mono",
        "notify": False, "streams": [{"type": "releases", "tag_prefix": "sdk-v"}],
    }]}
    (source,) = load_sources(write_registry(tmp_path, data))
    assert source.notify is False
    assert source.streams[0].tag_prefix == "sdk-v"


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"notify": "no"}, "must be true or false"),
        ({"streams": [{"type": "commits", "path": "spec", "tag_prefix": "v"}]}, "only allowed on releases"),
    ],
)
def test_notify_and_tag_prefix_are_validated(tmp_path, change, message):
    entry = {"id": "x", "integration": "x", "source_kind": "sdk_source", "repository": "o/x",
             "streams": [{"type": "releases"}]} | change
    with pytest.raises(RegistryError, match=message):
        load_sources(write_registry(tmp_path, {"sources": [entry]}))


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
        # Packages.
        (lambda s: s.update(packages=[]), r"packages: must be a non-empty list"),
        (lambda s: s.update(packages=[{"ecosystem": "maven", "name": "x"}]), "ecosystem 'maven' must be one of"),
        (lambda s: s.update(packages=[{"ecosystem": "pypi"}]), "'name' is required"),
        (lambda s: s.update(packages=[{"ecosystem": "pypi", "name": "x", "version": "1"}]), r"unknown keys \['version'\]"),
        (lambda s: s.update(packages=[{"ecosystem": "pypi", "name": "Foo_Bar"}, {"ecosystem": "pypi", "name": "foo-bar"}]), "duplicate packages"),
        (
            lambda s: s.update(streams=s["streams"][:1], packages=[{"ecosystem": "pypi", "name": "x"}]),
            "packages need a releases stream",
        ),
    ],
)
def test_invalid_entries_are_rejected(tmp_path, change, message):
    with pytest.raises(RegistryError, match=message):
        load_sources(write_registry(tmp_path, _broken(change)))


def test_packages_are_parsed_and_pypi_names_normalized(tmp_path):
    data = copy.deepcopy(VALID)
    data["sources"][0]["packages"] = [{"ecosystem": "pypi", "name": "Example_SDK"}, {"ecosystem": "npm", "name": "@example/sdk"}]
    (source,) = load_sources(write_registry(tmp_path, data))
    assert source.packages == (Package("pypi", "example-sdk"), Package("npm", "@example/sdk"))


def test_real_registry_declares_the_openai_package():
    by_id = {source.id: source for source in load_sources()}
    assert by_id["openai-python"].packages == (Package("pypi", "openai"),)
    # Twilio's releases are spec versions, not versions of a published package.
    assert by_id["twilio-oai"].packages == ()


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


# -- document rules (what manifest collects) ---------------------------------


def with_documents(stream_index, documents):
    """A copy of VALID whose stream ``stream_index`` has the given ``documents``."""
    data = copy.deepcopy(VALID)
    data["sources"][0]["streams"][stream_index]["documents"] = documents
    return data


def test_document_rules_are_parsed(tmp_path):
    data = with_documents(1, [
        {"folder": "", "files": ["CHANGELOG.md"], "format": "markdown"},
        {"folder": "spec/json", "files": ["*.json"], "format": "openapi_json"},
    ])
    (source,) = load_sources(write_registry(tmp_path, data))
    assert source.streams[1].documents == (
        DocumentRule(folder="", files=("CHANGELOG.md",), format="markdown"),
        DocumentRule(folder="spec/json", files=("*.json",), format="openapi_json"),
    )
    assert source.streams[0].documents == ()  # optional: watched for timing only


def test_real_registry_document_rules():
    """Stripe's legacy spec has no documents (its content duplicates latest/)."""
    streams = {source.stream_key(stream): stream for source in load_sources() for stream in source.streams}
    assert streams["stripe-openapi:commits:openapi/spec3.json"].documents == ()
    assert streams["stripe-openapi:commits:latest/openapi.spec3.json"].documents[0].files == ("openapi.spec3.json",)


@pytest.mark.parametrize(
    "stream_index, documents, message",
    [
        (1, [], "non-empty list"),
        (1, [{"folder": "", "files": ["a.md"], "format": "markdown", "fromat": "x"}], r"unknown keys \['fromat'\]"),
        (1, [{"folder": "/spec", "files": ["a.json"], "format": "openapi_json"}], "'folder' must be a string"),
        (1, [{"files": ["a.md"], "format": "markdown"}], "'folder' must be a string"),
        (1, [{"folder": "", "files": [], "format": "markdown"}], "'files' must be a non-empty list"),
        (1, [{"folder": "", "files": ["docs/a.md"], "format": "markdown"}], "'files' must be a non-empty list"),
        (1, [{"folder": "", "files": ["a.md"], "format": "pdf"}], "format 'pdf' must be one of"),
        # The commits stream watches spec/openapi.json; documents must be inside it.
        (0, [{"folder": "", "files": ["CHANGELOG.md"], "format": "markdown"}], "outside the watched path"),
        (0, [{"folder": "spec", "files": ["*.json"], "format": "openapi_json"}], "outside the watched path"),
    ],
)
def test_invalid_document_rules_are_rejected(tmp_path, stream_index, documents, message):
    with pytest.raises(RegistryError, match=message):
        load_sources(write_registry(tmp_path, with_documents(stream_index, documents)))


def test_commits_documents_inside_a_watched_folder_are_allowed(tmp_path):
    data = copy.deepcopy(VALID)
    data["sources"][0]["streams"][0] = {
        "type": "commits",
        "path": "descriptions",
        "documents": [{"folder": "descriptions/api", "files": ["*.json"], "format": "openapi_json"}],
    }
    (source,) = load_sources(write_registry(tmp_path, data))
    assert source.streams[0].documents[0].folder == "descriptions/api"
