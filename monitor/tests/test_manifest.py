"""Tests for the manifest step.

``FakeRepo`` stands in for GitHub: it serves folder listings per
(repository, folder, commit) and resolves tags to commits. Any listing it
wasn't given answers 404, like a folder that didn't exist at that version.
"""

import dataclasses
import json

import pytest

from bridgewatch_monitor.check import make_event
from bridgewatch_monitor.github import Commit, GitHubError, RateLimitExceeded, Release, RepoFile
from bridgewatch_monitor.manifest import manifest_stream, run_manifest
from bridgewatch_monitor.models import (
    DocumentRule,
    DocumentVersion,
    ManifestState,
    Package,
    Source,
    Stream,
    StreamProgress,
)
from bridgewatch_monitor.store import Store

NOW = "2026-10-17T20:05:00Z"

GITHUB = Source(
    id="github-rest-api",
    integration="github",
    source_kind="openapi_spec",
    repository="github/rest-api-description",
    streams=(
        Stream(
            "commits",
            "descriptions/api",
            documents=(
                DocumentRule("descriptions/api", ("api.json",), "openapi_json"),
                DocumentRule("descriptions/api", ("CHANGELOG.md",), "markdown"),
            ),
        ),
    ),
)
TWILIO = Source(
    id="twilio-oai",
    integration="twilio",
    source_kind="openapi_spec",
    repository="twilio/twilio-oai",
    streams=(
        Stream(
            "releases",
            documents=(
                DocumentRule("", ("CHANGES.md", "UPGRADE.md"), "markdown"),
                DocumentRule("spec/json", ("*.json",), "openapi_json"),
            ),
        ),
    ),
)
WATCH_ONLY = Source(
    id="stripe-openapi",
    integration="stripe",
    source_kind="openapi_spec",
    repository="stripe/openapi",
    streams=(Stream("commits", "openapi/spec3.json"),),
)
GH_STREAM, TW_STREAM = GITHUB.streams[0], TWILIO.streams[0]
GH_KEY, TW_KEY = "github-rest-api:commits:descriptions/api", "twilio-oai:releases"
EMPTY = ManifestState(streams={}, documents={})


class FakeRepo:
    def __init__(self, listings, tags=None):
        self.listings = listings  # (repository, folder, commit) -> files tuple, or an exception
        self.tags = tags or {}  # tag -> commit sha
        self.listed = []  # (folder, commit) per list_directory call

    def list_directory(self, repository, path, ref):
        self.listed.append((path, ref))
        answer = self.listings.get((repository, path, ref))
        if answer is None:
            raise GitHubError(f"GET /repos/{repository}/contents/{path} returned 404: Not Found", 404)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def resolve_commit_sha(self, repository, ref):
        return self.tags[ref]


def files(folder, **blobs):
    """A folder listing: ``files("descriptions/api", **{"api.json": "b1"})``."""
    prefix = f"{folder}/" if folder else ""
    return tuple(RepoFile(name, prefix + name, "file", sha, 1000) for name, sha in blobs.items())


def gh_event(sha, day):
    commit = Commit(sha, f"Update ({sha})", f"2026-10-{day:02d}T12:00:00Z", f"https://github.com/x/commit/{sha}")
    return make_event(GITHUB, GH_STREAM, commit, detected_at=NOW)


def tw_event(tag, day, release_id=1):
    release = Release(release_id, tag, tag, f"2026-10-{day:02d}T09:00:00Z", False, f"https://github.com/x/releases/{tag}")
    return make_event(TWILIO, TW_STREAM, release, detected_at=NOW, origin="backfill")


def gh_listing(sha, spec_blob, changelog_blob):
    return {("github/rest-api-description", "descriptions/api", sha): files(
        "descriptions/api", **{"api.json": spec_blob, "CHANGELOG.md": changelog_blob})}


def progress_at(event):
    return StreamProgress(event.event_id, event.occurred_at)


# -- choosing versions -------------------------------------------------------


def test_first_run_takes_only_the_newest_version():
    events = [gh_event("c1", 1), gh_event("c3", 3), gh_event("c2", 2)]
    repo = FakeRepo(gh_listing("c3", "spec-v3", "log-v3"))
    result = manifest_stream(GITHUB, GH_STREAM, events, repo, EMPTY)

    assert result.status == "ok"
    assert [ref for _, ref in repo.listed] == ["c3", "c3"]  # one listing per rule, newest only
    assert [entry.path for entry in result.entries] == ["descriptions/api/api.json", "descriptions/api/CHANGELOG.md"]
    assert result.progress == progress_at(events[1])
    assert result.versions_checked == 1


def test_entry_fields_match_the_agreed_format():
    events = [gh_event("c3", 3)]
    result = manifest_stream(GITHUB, GH_STREAM, events, FakeRepo(gh_listing("c3", "spec-v3", "log-v3")), EMPTY)
    spec = result.entries[0]

    assert spec.source_type == "external"
    assert spec.provider == "github"
    assert spec.title == "github/rest-api-description: descriptions/api/api.json (2026-10-03)"
    assert spec.source_uri == "https://raw.githubusercontent.com/github/rest-api-description/c3/descriptions/api/api.json"
    assert (spec.api_version, spec.sdk_version, spec.symbol) == (None, None, None)
    assert spec.commit_sha == "c3"
    assert spec.committed_at == "2026-10-03T12:00:00Z"
    assert spec.change_event_id == events[0].event_id
    assert spec.document_key == "github/rest-api-description:descriptions/api/api.json"
    assert spec.blob_sha == "spec-v3"
    assert spec.format == "openapi_json"
    assert result.entries[1].format == "markdown"
    assert result.documents[spec.document_key] == DocumentVersion("spec-v3", "c3", "2026-10-03T12:00:00Z")


def test_later_runs_look_only_at_newer_versions_and_skip_unchanged_files():
    c1, c2, c3 = gh_event("c1", 1), gh_event("c2", 2), gh_event("c3", 3)
    state = ManifestState(
        streams={GH_KEY: progress_at(c1)},
        documents={
            "github/rest-api-description:descriptions/api/api.json": DocumentVersion("spec-v1", "c1", c1.occurred_at),
            "github/rest-api-description:descriptions/api/CHANGELOG.md": DocumentVersion("log-v1", "c1", c1.occurred_at),
        },
    )
    repo = FakeRepo({**gh_listing("c2", "spec-v2", "log-v1"), **gh_listing("c3", "spec-v2", "log-v3")})
    result = manifest_stream(GITHUB, GH_STREAM, [c1, c2, c3], repo, state)

    assert sorted({ref for _, ref in repo.listed}) == ["c2", "c3"]  # c1 was done already
    # c2 changed the spec only; c3 changed the changelog only.
    assert [(entry.commit_sha, entry.path.split("/")[-1]) for entry in result.entries] == [
        ("c2", "api.json"),
        ("c3", "CHANGELOG.md"),
    ]
    assert result.unchanged == 2
    assert result.progress == progress_at(c3)


def test_nothing_new_since_last_run():
    c1 = gh_event("c1", 1)
    state = ManifestState(streams={GH_KEY: progress_at(c1)}, documents={})
    repo = FakeRepo({})
    result = manifest_stream(GITHUB, GH_STREAM, [c1], repo, state)

    assert result.status == "ok"
    assert result.entries == ()
    assert repo.listed == []
    assert result.progress is None  # nothing new completed: keep the saved progress


def test_duplicate_events_are_looked_at_once():
    c3 = gh_event("c3", 3)
    repo = FakeRepo(gh_listing("c3", "s", "l"))
    result = manifest_stream(GITHUB, GH_STREAM, [c3, c3], repo, EMPTY)
    assert len(result.entries) == 2
    assert result.versions_checked == 1


def test_stream_without_documents_is_watch_only():
    result = manifest_stream(WATCH_ONLY, WATCH_ONLY.streams[0], [], FakeRepo({}), EMPTY)
    assert result.status == "watch only"


def test_stream_with_no_events_yet():
    result = manifest_stream(GITHUB, GH_STREAM, [tw_event("2.10.0", 12)], FakeRepo({}), EMPTY)
    assert result.status == "no events"


# -- releases ----------------------------------------------------------------


def test_release_tag_is_resolved_and_wildcards_match():
    event = tw_event("v2.10.0", 12)
    commit = "d977514296"
    repo = FakeRepo(
        {
            ("twilio/twilio-oai", "", commit): files("", **{"CHANGES.md": "ch", "UPGRADE.md": "up", "README.md": "rd"})
            + (RepoFile("spec", "spec", "dir", "tree", 0),),
            ("twilio/twilio-oai", "spec/json", commit): files("spec/json", **{"b_v1.json": "b", "a_v1.json": "a", "notes.txt": "n"}),
        },
        tags={"v2.10.0": commit},
    )
    result = manifest_stream(TWILIO, TW_STREAM, [event], repo, EMPTY)

    assert all(ref == commit for _, ref in repo.listed)  # listed at the commit, not the tag
    assert [entry.path for entry in result.entries] == [
        "CHANGES.md",
        "UPGRADE.md",
        "spec/json/a_v1.json",  # wildcard *.json, sorted; notes.txt and README.md not selected
        "spec/json/b_v1.json",
    ]
    first = result.entries[0]
    assert first.sdk_version == "2.10.0"  # leading v removed
    assert first.packages == ()  # TWILIO declares none
    assert first.commit_sha == commit
    assert first.source_uri == f"https://raw.githubusercontent.com/twilio/twilio-oai/{commit}/CHANGES.md"
    assert first.title == "twilio/twilio-oai: CHANGES.md (v2.10.0, 2026-10-12)"


def test_entries_carry_the_source_packages_into_the_manifest_file(tmp_path):
    source = dataclasses.replace(TWILIO, packages=(Package("pypi", "twilio-oai"),))
    commit = "d977514296"
    repo = FakeRepo(
        {
            ("twilio/twilio-oai", "", commit): files("", **{"CHANGES.md": "ch", "UPGRADE.md": "up"}),
            ("twilio/twilio-oai", "spec/json", commit): files("spec/json", **{"a_v1.json": "a"}),
        },
        tags={"v2.10.0": commit},
    )
    result = manifest_stream(source, TW_STREAM, [tw_event("v2.10.0", 12)], repo, EMPTY)
    assert {entry.packages for entry in result.entries} == {(Package("pypi", "twilio-oai"),)}

    path = Store(tmp_path).write_manifest(list(result.entries), NOW)
    written = json.loads(path.read_text())
    assert written[0]["packages"] == [{"ecosystem": "pypi", "name": "twilio-oai"}]


# -- missing folders and files -----------------------------------------------


def test_missing_folder_at_newest_version_is_an_error():
    result = manifest_stream(GITHUB, GH_STREAM, [gh_event("c3", 3)], FakeRepo({}), EMPTY)
    assert result.status == "error"
    assert "folder 'descriptions/api' not found" in result.error
    assert result.entries == ()
    assert result.progress is None  # retried next run


def test_missing_folder_at_older_version_is_skipped():
    """Like Stripe's latest/ before January 2026: it simply didn't exist yet."""
    c1, c2, c3 = gh_event("c1", 1), gh_event("c2", 2), gh_event("c3", 3)
    state = ManifestState(streams={GH_KEY: progress_at(c1)}, documents={})
    repo = FakeRepo(gh_listing("c3", "s3", "l3"))  # nothing at c2
    result = manifest_stream(GITHUB, GH_STREAM, [c1, c2, c3], repo, state)

    assert result.status == "ok"
    assert {entry.commit_sha for entry in result.entries} == {"c3"}
    assert result.versions_checked == 2


def test_missing_named_file_at_newest_version_is_an_error():
    repo = FakeRepo({("github/rest-api-description", "descriptions/api", "c3"): files("descriptions/api", **{"api.json": "s"})})
    result = manifest_stream(GITHUB, GH_STREAM, [gh_event("c3", 3)], repo, EMPTY)
    assert result.status == "error"
    assert "descriptions/api/CHANGELOG.md not found" in result.error


def test_missing_named_file_at_older_version_is_skipped():
    c1, c2 = gh_event("c1", 1), gh_event("c2", 2)
    state = ManifestState(streams={GH_KEY: progress_at(c1)}, documents={})
    listing = {("github/rest-api-description", "descriptions/api", "c2"): files("descriptions/api", **{"api.json": "s"})}
    c3 = gh_event("c3", 3)
    repo = FakeRepo({**listing, **gh_listing("c3", "s", "l3")})
    result = manifest_stream(GITHUB, GH_STREAM, [c1, c2, c3], repo, state)

    assert result.status == "ok"
    assert [(entry.commit_sha, entry.path.split("/")[-1]) for entry in result.entries] == [
        ("c2", "api.json"),
        ("c3", "CHANGELOG.md"),
    ]


# -- failures part-way -------------------------------------------------------


def test_error_keeps_completed_versions_and_resumes_at_the_failed_one():
    c1, c2, c3 = gh_event("c1", 1), gh_event("c2", 2), gh_event("c3", 3)
    state = ManifestState(streams={GH_KEY: progress_at(c1)}, documents={})
    repo = FakeRepo({**gh_listing("c2", "s2", "l2"), ("github/rest-api-description", "descriptions/api", "c3"): GitHubError("server error", 502)})
    result = manifest_stream(GITHUB, GH_STREAM, [c1, c2, c3], repo, state)

    assert result.status == "error"
    assert {entry.commit_sha for entry in result.entries} == {"c2"}
    assert result.progress == progress_at(c2)  # next run starts at c3


def test_rate_limit_is_reported():
    error = RateLimitExceeded("limit", 403, "2026-10-17T21:00:00Z")
    repo = FakeRepo({("github/rest-api-description", "descriptions/api", "c3"): error})
    result = manifest_stream(GITHUB, GH_STREAM, [gh_event("c3", 3)], repo, EMPTY)
    assert result.rate_limited
    assert result.reset_at == "2026-10-17T21:00:00Z"


# -- run_manifest ------------------------------------------------------------


def test_run_writes_a_manifest_and_state_then_nothing_when_unchanged(tmp_path):
    store = Store(tmp_path)
    c3 = gh_event("c3", 3)
    store.append_events([c3])

    summary = run_manifest([GITHUB, WATCH_ONLY], store, FakeRepo(gh_listing("c3", "s3", "l3")), now=lambda: NOW)

    assert summary.entries == 2
    assert summary.manifest_path == tmp_path / "manifests" / "2026-10-17T200500Z.json"
    written = json.loads(summary.manifest_path.read_text())
    assert [entry["path"] for entry in written] == ["descriptions/api/api.json", "descriptions/api/CHANGELOG.md"]
    assert list(written[0])[:7] == ["source_type", "provider", "title", "source_uri", "api_version", "sdk_version", "symbol"]
    state = store.load_manifest_state()
    assert state.streams[GH_KEY] == progress_at(c3)
    assert len(state.documents) == 2

    again = run_manifest([GITHUB, WATCH_ONLY], store, FakeRepo({}), now=lambda: "2026-10-17T21:05:00Z")
    assert again.entries == 0
    assert again.manifest_path is None
    assert sorted(p.name for p in (tmp_path / "manifests").iterdir()) == ["2026-10-17T200500Z.json"]


def test_new_check_event_produces_a_manifest_with_only_the_changed_document(tmp_path):
    store = Store(tmp_path)
    c3, c4 = gh_event("c3", 3), gh_event("c4", 4)
    store.append_events([c3])
    run_manifest([GITHUB], store, FakeRepo(gh_listing("c3", "s3", "l3")), now=lambda: NOW)

    store.append_events([c4])
    summary = run_manifest([GITHUB], store, FakeRepo(gh_listing("c4", "s4", "l3")), now=lambda: "2026-10-18T09:00:00Z")

    written = json.loads(summary.manifest_path.read_text())
    assert [(entry["commit_sha"], entry["path"]) for entry in written] == [("c4", "descriptions/api/api.json")]


def test_crash_still_saves_streams_already_done(tmp_path):
    store = Store(tmp_path)
    store.append_events([gh_event("c3", 3), tw_event("2.10.0", 12)])

    class Crashes(FakeRepo):
        def resolve_commit_sha(self, repository, ref):
            raise RuntimeError("bug")

    with pytest.raises(RuntimeError, match="bug"):
        run_manifest([GITHUB, TWILIO], store, Crashes(gh_listing("c3", "s3", "l3")), now=lambda: NOW)

    assert len(json.loads((tmp_path / "manifests" / "2026-10-17T200500Z.json").read_text())) == 2
    assert GH_KEY in store.load_manifest_state().streams
    assert TW_KEY not in store.load_manifest_state().streams


def test_only_selects_sources(tmp_path):
    store = Store(tmp_path)
    store.append_events([gh_event("c3", 3)])
    repo = FakeRepo(gh_listing("c3", "s3", "l3"))
    summary = run_manifest([GITHUB, TWILIO], store, repo, only=["twilio-oai"], now=lambda: NOW)
    assert repo.listed == []
    assert [result.stream_key for result in summary.results] == [TW_KEY]
