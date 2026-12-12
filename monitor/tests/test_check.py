"""Tests for the check logic.

GitHub is replaced by ``FakeGitHub``, which returns ready-made ``ListResult``
objects. The client's own behavior (pagination, retries, parsing) is tested
in ``test_github.py``; here we only test what ``check`` does with its answers.
"""

import dataclasses

import pytest

from bridgewatch_monitor.check import check_stream, run_check
from bridgewatch_monitor.github import Commit, GitHubError, ListResult, RateLimitExceeded, Release
from bridgewatch_monitor.models import Source, Stream, StreamState, make_event_id
from bridgewatch_monitor.store import Store

NOW = "2026-10-17T15:30:00Z"
EARLIER = "2026-10-16T15:30:00Z"

STRIPE = Source(
    id="stripe-openapi",
    integration="stripe",
    source_kind="openapi_spec",
    repository="stripe/openapi",
    streams=(Stream("commits", "latest/openapi.spec3.json"),),
)
OPENAI = Source(
    id="openai-python",
    integration="openai",
    source_kind="sdk_source",
    repository="openai/openai-python",
    streams=(Stream("releases"),),
)
COMMITS = STRIPE.streams[0]
RELEASES = OPENAI.streams[0]
COMMITS_KEY = "stripe-openapi:commits:latest/openapi.spec3.json"
RELEASES_KEY = "openai-python:releases"


class FakeGitHub:
    """Stands in for ``GitHubClient``.

    ``answers`` maps ``(repository, path)`` (path ``None`` for releases) to a
    ``ListResult`` to return or an exception to raise. Every call is recorded.
    """

    def __init__(self, answers):
        self.answers = answers
        self.calls = []

    def list_commits(self, repository, path, *, etag=None, until_sha=None):
        self.calls.append({"repository": repository, "path": path, "etag": etag, "until_sha": until_sha})
        return self._answer(repository, path)

    def list_releases(self, repository, *, etag=None):
        self.calls.append({"repository": repository, "etag": etag})
        return self._answer(repository, None)

    def _answer(self, repository, path):
        answer = self.answers[(repository, path)]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def changed(items, *, etag='W/"new"', found_until_sha=True):
    """A 200 answer with ``items`` (newest first, as GitHub lists them)."""
    return ListResult(
        status=200,
        not_modified=False,
        etag=etag,
        items=tuple(items),
        found_until_sha=found_until_sha,
        bytes=1500,
        requests=1,
        ratelimit_remaining=4990,
    )


NOT_MODIFIED = ListResult(
    status=304,
    not_modified=True,
    etag='W/"old"',
    items=(),
    found_until_sha=True,
    bytes=0,
    requests=1,
    ratelimit_remaining=4990,
)


def commit(sha, day):
    return Commit(
        sha=sha,
        title=f"Update OpenAPI ({sha})",
        committed_at=f"2026-10-{day:02d}T12:00:00Z",
        url=f"https://github.com/stripe/openapi/commit/{sha}",
    )


def release(release_id, tag, day, prerelease=False):
    return Release(
        id=release_id,
        tag=tag,
        name=tag,
        published_at=f"2026-10-{day:02d}T00:00:00Z",
        prerelease=prerelease,
        url=f"https://github.com/openai/openai-python/releases/tag/{tag}",
    )


def commits_state(last_sha="c1"):
    return StreamState(etag='W/"old"', last_sha=last_sha, last_checked_at=EARLIER, last_changed_at="2026-10-01T12:00:00Z")


def releases_state(seen=(102, 101)):
    return StreamState(
        etag='W/"old"', seen_release_ids=seen, last_checked_at=EARLIER, last_changed_at="2026-10-01T00:00:00Z"
    )


def check_commits(answer, state, **kwargs):
    github = FakeGitHub({("stripe/openapi", "latest/openapi.spec3.json"): answer})
    return check_stream(STRIPE, COMMITS, state, github, checked_at=NOW, **kwargs), github


def check_releases(answer, state, **kwargs):
    github = FakeGitHub({("openai/openai-python", None): answer})
    return check_stream(OPENAI, RELEASES, state, github, checked_at=NOW, **kwargs), github


# -- commits -----------------------------------------------------------------


def test_commits_baseline_records_newest_commit_without_events():
    result, github = check_commits(changed([commit("c3", 3), commit("c2", 2)]), state=None)

    assert github.calls == [
        {"repository": "stripe/openapi", "path": "latest/openapi.spec3.json", "etag": None, "until_sha": None}
    ]
    assert result.events == ()
    assert result.state == StreamState(
        etag='W/"new"', last_sha="c3", last_checked_at=NOW, last_changed_at="2026-10-03T12:00:00Z"
    )
    assert result.poll.baseline
    assert result.poll.new_events == 0
    assert result.poll.error is None


def test_commits_baseline_with_no_commits_is_an_error():
    """A misspelled path returns an empty list, not a 404; it must not pass silently."""
    result, _ = check_commits(changed([]), state=None)

    assert result.state is None  # nothing saved, so the error repeats until fixed
    assert "no commits touch path 'latest/openapi.spec3.json'" in result.poll.error
    assert result.poll.status == 200
    assert not result.poll.baseline


def test_commits_not_modified_only_updates_check_time():
    state = commits_state()
    result, github = check_commits(NOT_MODIFIED, state)

    assert github.calls[0]["etag"] == 'W/"old"'
    assert github.calls[0]["until_sha"] == "c1"
    assert result.events == ()
    assert result.state == StreamState(
        etag='W/"old"', last_sha="c1", last_checked_at=NOW, last_changed_at="2026-10-01T12:00:00Z"
    )
    assert result.poll.status == 304
    assert result.poll.bytes == 0
    assert not result.poll.baseline


def test_new_commits_become_events_oldest_first():
    result, _ = check_commits(changed([commit("c3", 3), commit("c2", 2)]), commits_state())

    assert [event.ref for event in result.events] == ["c2", "c3"]
    event = result.events[0]
    assert event.event_id == make_event_id(COMMITS_KEY, "c2")
    assert (event.source_id, event.integration, event.source_kind) == ("stripe-openapi", "stripe", "openapi_spec")
    assert (event.repository, event.stream, event.path) == ("stripe/openapi", "commits", "latest/openapi.spec3.json")
    assert event.title == "Update OpenAPI (c2)"
    assert event.occurred_at == "2026-10-02T12:00:00Z"
    assert event.detected_at == NOW
    assert event.prerelease is None

    assert result.state.last_sha == "c3"
    assert result.state.etag == 'W/"new"'
    assert result.state.last_changed_at == "2026-10-03T12:00:00Z"
    assert result.poll.new_events == 2
    assert not result.poll.gap


def test_last_seen_commit_not_found_is_a_gap():
    result, _ = check_commits(changed([commit("c9", 9), commit("c8", 8)], found_until_sha=False), commits_state())

    assert result.poll.gap
    assert [event.ref for event in result.events] == ["c8", "c9"]  # what was found is still recorded
    assert result.state.last_sha == "c9"  # and the next check starts cleanly


def test_events_already_recorded_are_skipped():
    """After a crash, the same commits are detected again; their ids are already saved."""
    already = {make_event_id(COMMITS_KEY, "c2")}
    result, _ = check_commits(changed([commit("c3", 3), commit("c2", 2)]), commits_state(), known_event_ids=already)

    assert [event.ref for event in result.events] == ["c3"]
    assert result.poll.new_events == 1
    assert result.state.last_sha == "c3"


# -- releases ----------------------------------------------------------------


def test_releases_baseline_records_seen_ids():
    result, github = check_releases(changed([release(102, "v1.2.0", 2), release(101, "v1.1.0", 1)]), state=None)

    assert github.calls == [{"repository": "openai/openai-python", "etag": None}]
    assert result.events == ()
    assert result.state == StreamState(
        etag='W/"new"', seen_release_ids=(102, 101), last_checked_at=NOW, last_changed_at="2026-10-02T00:00:00Z"
    )
    assert result.poll.baseline


def test_releases_baseline_with_no_releases_is_fine():
    """Unlike an empty commits path, a repository may simply not have released yet."""
    result, _ = check_releases(changed([]), state=None)
    assert result.poll.error is None
    assert result.state.seen_release_ids == ()


def test_new_releases_are_found_by_id():
    page = [release(104, "v1.4.0rc1", 4, prerelease=True), release(103, "v1.3.0", 3), release(102, "v1.2.0", 2)]
    result, _ = check_releases(changed(page), releases_state(seen=(102, 101)))

    assert [(event.ref, event.prerelease) for event in result.events] == [("v1.3.0", False), ("v1.4.0rc1", True)]
    event = result.events[0]
    assert event.event_id == make_event_id(RELEASES_KEY, "v1.3.0")
    assert (event.stream, event.path) == ("releases", None)
    assert event.title == "v1.3.0"
    assert event.occurred_at == "2026-10-03T00:00:00Z"

    assert result.state.seen_release_ids == (104, 103, 102)
    assert result.state.last_changed_at == "2026-10-04T00:00:00Z"
    assert not result.poll.gap


def test_tag_prefix_keeps_only_this_packages_releases():
    """In a monorepo, other packages' releases are remembered as seen but are not events."""
    mono = dataclasses.replace(RELEASES, tag_prefix="sdk-v")
    page = [release(105, "vertex-sdk-v1.2.0", 5), release(104, "sdk-v1.20.0", 4), release(102, "sdk-v1.19.0", 2)]
    github = FakeGitHub({("openai/openai-python", None): changed(page)})

    result = check_stream(OPENAI, mono, releases_state(seen=(102, 101)), github, checked_at=NOW)

    assert [event.ref for event in result.events] == ["sdk-v1.20.0"]
    assert result.state.seen_release_ids == (105, 104, 102)
    assert not result.poll.gap


def test_releases_with_no_previously_seen_release_on_the_page_is_a_gap():
    page = [release(106, "v1.6.0", 6), release(105, "v1.5.0", 5)]
    result, _ = check_releases(changed(page), releases_state(seen=(102, 101)))

    assert result.poll.gap
    assert len(result.events) == 2


def test_releases_page_changed_without_new_releases():
    """E.g. a release's notes were edited: the page changed, but nothing is new."""
    result, _ = check_releases(changed([release(102, "v1.2.0", 2), release(101, "v1.1.0", 1)]), releases_state())

    assert result.events == ()
    assert not result.poll.gap
    assert result.state.last_changed_at == "2026-10-01T00:00:00Z"  # unchanged


def test_releases_not_modified():
    result, github = check_releases(NOT_MODIFIED, releases_state())
    assert github.calls[0]["etag"] == 'W/"old"'
    assert result.events == ()
    assert result.state.seen_release_ids == (102, 101)
    assert result.state.last_checked_at == NOW


# -- failures ----------------------------------------------------------------


def test_github_error_leaves_state_untouched():
    result, _ = check_commits(GitHubError("GET /repos/stripe/openapi/commits returned 404: Not Found", 404), commits_state())

    assert result.state is None  # meaning: keep the saved state as it is
    assert result.events == ()
    assert result.poll.status == 404
    assert "404" in result.poll.error
    assert not result.rate_limited


def test_rate_limit_is_reported():
    error = RateLimitExceeded("GitHub rate limit reached (403)", 403, "2026-10-17T16:40:41Z")
    result, _ = check_releases(error, releases_state())

    assert result.rate_limited
    assert result.reset_at == "2026-10-17T16:40:41Z"
    assert result.state is None
    assert result.poll.status == 403
    assert result.poll.error == "GitHub rate limit reached (403)"


# -- run_check ---------------------------------------------------------------


def both_changed():
    return FakeGitHub(
        {
            ("stripe/openapi", "latest/openapi.spec3.json"): changed([commit("c3", 3), commit("c2", 2)]),
            ("openai/openai-python", None): changed([release(103, "v1.3.0", 3), release(102, "v1.2.0", 2)]),
        }
    )


def test_first_run_is_a_baseline_and_second_run_finds_changes(tmp_path):
    store = Store(tmp_path)
    first = run_check(
        [STRIPE, OPENAI],
        store,
        FakeGitHub(
            {
                ("stripe/openapi", "latest/openapi.spec3.json"): changed([commit("c1", 1)]),
                ("openai/openai-python", None): changed([release(102, "v1.2.0", 2)]),
            }
        ),
        now=lambda: NOW,
    )
    assert first.new_events == 0
    assert store.load_events() == []
    assert set(store.load_state()) == {COMMITS_KEY, RELEASES_KEY}

    second = run_check([STRIPE, OPENAI], store, both_changed(), now=lambda: NOW)
    assert second.new_events == 3  # commits c2, c3 and release v1.3.0
    assert second.errors == 0
    assert not second.rate_limited
    assert [event.ref for event in store.load_events()] == ["c2", "c3", "v1.3.0"]
    assert len(store.load_polls()) == 4  # two streams, two runs
    assert store.load_state()[COMMITS_KEY].last_sha == "c3"


def test_saves_in_order_events_polls_state(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.save_state({COMMITS_KEY: commits_state(), RELEASES_KEY: releases_state()})
    order = []
    for name in ("append_events", "append_polls", "save_state"):
        original = getattr(store, name)
        monkeypatch.setattr(store, name, lambda arg, _name=name, _original=original: (order.append(_name), _original(arg)))

    run_check([STRIPE, OPENAI], store, both_changed(), now=lambda: NOW)
    assert order == ["append_events", "append_polls", "save_state"]


def test_rate_limit_stops_the_run_but_saves_finished_streams(tmp_path):
    store = Store(tmp_path)
    store.save_state({COMMITS_KEY: commits_state(), RELEASES_KEY: releases_state()})
    github = FakeGitHub(
        {
            ("stripe/openapi", "latest/openapi.spec3.json"): RateLimitExceeded("limit", 403, "2026-10-17T16:40:41Z"),
            ("openai/openai-python", None): changed([release(103, "v1.3.0", 3)]),
        }
    )

    summary = run_check([STRIPE, OPENAI], store, github, now=lambda: NOW)

    assert summary.rate_limited
    assert summary.reset_at == "2026-10-17T16:40:41Z"
    assert len(github.calls) == 1  # openai-python was never checked
    polls = store.load_polls()
    assert [(poll.stream_key, poll.error) for poll in polls] == [(COMMITS_KEY, "limit")]
    assert store.load_state()[COMMITS_KEY] == commits_state()  # unchanged


def test_crash_mid_run_still_saves_streams_already_checked(tmp_path):
    store = Store(tmp_path)
    store.save_state({COMMITS_KEY: commits_state(), RELEASES_KEY: releases_state()})
    github = FakeGitHub(
        {
            ("stripe/openapi", "latest/openapi.spec3.json"): changed([commit("c2", 2)]),
            ("openai/openai-python", None): RuntimeError("bug"),
        }
    )

    with pytest.raises(RuntimeError, match="bug"):
        run_check([STRIPE, OPENAI], store, github, now=lambda: NOW)

    assert [event.ref for event in store.load_events()] == ["c2"]
    assert store.load_state()[COMMITS_KEY].last_sha == "c2"
    assert store.load_state()[RELEASES_KEY] == releases_state()


def test_error_on_one_stream_does_not_stop_the_others(tmp_path):
    store = Store(tmp_path)
    store.save_state({COMMITS_KEY: commits_state(), RELEASES_KEY: releases_state()})
    github = FakeGitHub(
        {
            ("stripe/openapi", "latest/openapi.spec3.json"): GitHubError("server error", 502),
            ("openai/openai-python", None): changed([release(103, "v1.3.0", 3), release(102, "v1.2.0", 2)]),
        }
    )

    summary = run_check([STRIPE, OPENAI], store, github, now=lambda: NOW)

    assert summary.errors == 1
    assert summary.new_events == 1
    assert store.load_state()[COMMITS_KEY] == commits_state()  # failed stream: untouched
    assert store.load_state()[RELEASES_KEY].seen_release_ids == (103, 102)


def test_only_checks_selected_sources(tmp_path):
    github = both_changed()
    run_check([STRIPE, OPENAI], Store(tmp_path), github, only=["openai-python"], now=lambda: NOW)
    assert [call["repository"] for call in github.calls] == ["openai/openai-python"]


def test_only_rejects_unknown_source_ids(tmp_path):
    github = both_changed()
    with pytest.raises(ValueError, match="stripe-openpai"):
        run_check([STRIPE, OPENAI], Store(tmp_path), github, only=["stripe-openpai"], now=lambda: NOW)
    assert github.calls == []  # rejected before any request


def test_state_of_streams_not_in_registry_is_kept(tmp_path):
    store = Store(tmp_path)
    retired = StreamState(last_sha="old", last_checked_at=EARLIER)
    store.save_state({"retired-source:commits:spec.json": retired, RELEASES_KEY: releases_state()})

    run_check([OPENAI], store, both_changed(), now=lambda: NOW)

    assert store.load_state()["retired-source:commits:spec.json"] == retired


def test_rerun_after_lost_state_does_not_duplicate_events(tmp_path):
    """Simulates a crash between appending events and saving state."""
    store = Store(tmp_path)
    store.save_state({COMMITS_KEY: commits_state(), RELEASES_KEY: releases_state()})
    run_check([STRIPE, OPENAI], store, both_changed(), now=lambda: NOW)

    # Put the old state back, as if save_state never happened, and run again.
    store.save_state({COMMITS_KEY: commits_state(), RELEASES_KEY: releases_state()})
    summary = run_check([STRIPE, OPENAI], store, both_changed(), now=lambda: NOW)

    assert summary.new_events == 0
    assert [event.ref for event in store.load_events()] == ["c2", "c3", "v1.3.0"]


def test_poll_model_defers_recent_release_check(tmp_path, monkeypatch):
    import json

    model = tmp_path / "model.json"
    model.write_text(json.dumps({"median_hours": {RELEASES_KEY: 48}}))
    monkeypatch.setenv("BRIDGEWATCH_POLL_MODEL", str(model))
    store = Store(tmp_path)
    github = both_changed()
    first = run_check([OPENAI], store, github, now=lambda: NOW)
    assert len(first.results) == 1
    assert not run_check([OPENAI], store, github, now=lambda: NOW).results
    assert len(github.calls) == 1
