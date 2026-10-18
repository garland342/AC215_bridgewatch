"""Tests for backfill.

GitHub is replaced by ``FakeHistory``, which returns ready-made
``HistoryResult`` objects; paging through real history is tested in
``test_github.py``.
"""

import pytest

from bridgewatch_monitor.backfill import backfill_stream, run_backfill
from bridgewatch_monitor.check import make_event
from bridgewatch_monitor.github import Commit, GitHubError, HistoryResult, RateLimitExceeded, Release
from bridgewatch_monitor.models import Source, Stream, StreamState, make_event_id
from bridgewatch_monitor.store import Store

NOW = "2026-10-17T19:30:00Z"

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
COMMITS_KEY = "stripe-openapi:commits:latest/openapi.spec3.json"
RELEASES_KEY = "openai-python:releases"


class FakeHistory:
    """Stands in for ``GitHubClient``'s history methods; records each call."""

    def __init__(self, answers):
        self.answers = answers  # repository -> HistoryResult or exception
        self.calls = []

    def history_commits(self, repository, path, *, since=None):
        self.calls.append({"repository": repository, "path": path, "since": since})
        return self._answer(repository)

    def history_releases(self, repository, *, since=None):
        self.calls.append({"repository": repository, "since": since})
        return self._answer(repository)

    def _answer(self, repository):
        answer = self.answers[repository]
        if isinstance(answer, BaseException):
            raise answer
        return answer


def history(items, complete=True):
    """A history answer; ``items`` newest first, as GitHub lists them."""
    return HistoryResult(items=tuple(items), complete=complete, requests=2, bytes=50_000)


def commit(sha, day):
    return Commit(sha, f"Update ({sha})", f"2026-0{day}-01T12:00:00Z", f"https://github.com/stripe/openapi/commit/{sha}")


def release(release_id, tag, day):
    return Release(release_id, tag, tag, f"2026-0{day}-01T00:00:00Z", False, f"https://github.com/o/r/releases/tag/{tag}")


STRIPE_HISTORY = history([commit("c3", 3), commit("c2", 2), commit("c1", 1)])
OPENAI_HISTORY = history([release(2, "v1.1.0", 2), release(1, "v1.0.0", 1)])


def both():
    return FakeHistory({"stripe/openapi": STRIPE_HISTORY, "openai/openai-python": OPENAI_HISTORY})


# -- one stream --------------------------------------------------------------


def test_history_becomes_backfill_events_oldest_first():
    github = FakeHistory({"stripe/openapi": STRIPE_HISTORY})
    result = backfill_stream(STRIPE, STRIPE.streams[0], github, recorded_at=NOW)

    assert github.calls == [{"repository": "stripe/openapi", "path": "latest/openapi.spec3.json", "since": None}]
    assert [event.ref for event in result.events] == ["c1", "c2", "c3"]
    assert all(event.origin == "backfill" for event in result.events)
    assert all(event.detected_at == NOW for event in result.events)  # when recorded, not detected
    assert result.events[0].occurred_at == "2026-01-01T12:00:00Z"  # the real upstream time
    assert result.found == 3
    assert result.complete
    assert result.error is None


def test_same_event_id_as_check_would_give():
    """The guarantee that lets check and backfill never duplicate each other."""
    github = FakeHistory({"stripe/openapi": STRIPE_HISTORY})
    result = backfill_stream(STRIPE, STRIPE.streams[0], github, recorded_at=NOW)

    from_check = make_event(STRIPE, STRIPE.streams[0], commit("c1", 1), detected_at="2026-01-01T13:00:00Z")
    assert result.events[0].event_id == from_check.event_id == make_event_id(COMMITS_KEY, "c1")


def test_since_is_passed_to_github():
    github = FakeHistory({"openai/openai-python": OPENAI_HISTORY})
    backfill_stream(OPENAI, OPENAI.streams[0], github, since="2025-01-01T00:00:00Z", recorded_at=NOW)
    assert github.calls == [{"repository": "openai/openai-python", "since": "2025-01-01T00:00:00Z"}]


def test_already_recorded_events_are_skipped():
    known = {make_event_id(COMMITS_KEY, "c3")}  # e.g. check recorded it live
    github = FakeHistory({"stripe/openapi": STRIPE_HISTORY})
    result = backfill_stream(STRIPE, STRIPE.streams[0], github, known_event_ids=known, recorded_at=NOW)

    assert [event.ref for event in result.events] == ["c1", "c2"]
    assert result.found == 3


def test_incomplete_history_is_reported():
    github = FakeHistory({"stripe/openapi": history([commit("c1", 1)], complete=False)})
    result = backfill_stream(STRIPE, STRIPE.streams[0], github, recorded_at=NOW)
    assert not result.complete
    assert len(result.events) == 1  # what was read is still recorded


def test_github_error_is_reported():
    github = FakeHistory({"stripe/openapi": GitHubError("GET ... returned 404: Not Found", 404)})
    result = backfill_stream(STRIPE, STRIPE.streams[0], github, recorded_at=NOW)
    assert result.events == ()
    assert "404" in result.error
    assert not result.rate_limited


# -- run_backfill ------------------------------------------------------------


def test_appends_events_and_touches_nothing_else(tmp_path):
    store = Store(tmp_path)
    summary = run_backfill([STRIPE, OPENAI], store, both(), now=lambda: NOW)

    assert summary.new_events == 5
    assert summary.errors == 0
    assert [event.ref for event in store.load_events()] == ["c1", "c2", "c3", "v1.0.0", "v1.1.0"]
    # Never state (check's memory) or polls (the cost of scheduled checking).
    assert not store.state_path.exists()
    assert not store.polls_path.exists()


def test_rerun_records_nothing_new(tmp_path):
    store = Store(tmp_path)
    run_backfill([STRIPE, OPENAI], store, both(), now=lambda: NOW)
    second = run_backfill([STRIPE, OPENAI], store, both(), now=lambda: NOW)

    assert second.new_events == 0
    assert len(store.load_events()) == 5


def test_skips_events_check_already_recorded_and_leaves_state_alone(tmp_path):
    store = Store(tmp_path)
    live = make_event(STRIPE, STRIPE.streams[0], commit("c3", 3), detected_at="2026-03-01T13:00:00Z")
    store.append_events([live])
    state = {COMMITS_KEY: StreamState(etag='W/"x"', last_sha="c3", last_checked_at="2026-10-17T19:00:00Z")}
    store.save_state(state)

    run_backfill([STRIPE], store, both(), now=lambda: NOW)

    events = store.load_events()
    # The live event stays first and keeps origin "check"; history is appended after it.
    assert [(event.ref, event.origin) for event in events] == [
        ("c3", "check"),
        ("c1", "backfill"),
        ("c2", "backfill"),
    ]
    assert store.load_state() == state


def test_error_on_one_stream_does_not_stop_the_others(tmp_path):
    store = Store(tmp_path)
    github = FakeHistory({"stripe/openapi": GitHubError("server error", 502), "openai/openai-python": OPENAI_HISTORY})
    summary = run_backfill([STRIPE, OPENAI], store, github, now=lambda: NOW)

    assert summary.errors == 1
    assert [event.ref for event in store.load_events()] == ["v1.0.0", "v1.1.0"]


def test_rate_limit_stops_the_run_but_saves_finished_streams(tmp_path):
    store = Store(tmp_path)
    github = FakeHistory(
        {"stripe/openapi": STRIPE_HISTORY, "openai/openai-python": RateLimitExceeded("limit", 403, "2026-10-17T20:00:00Z")}
    )
    summary = run_backfill([STRIPE, OPENAI], store, github, now=lambda: NOW)

    assert summary.rate_limited
    assert summary.reset_at == "2026-10-17T20:00:00Z"
    assert [event.ref for event in store.load_events()] == ["c1", "c2", "c3"]


def test_crash_still_saves_finished_streams(tmp_path):
    store = Store(tmp_path)
    github = FakeHistory({"stripe/openapi": STRIPE_HISTORY, "openai/openai-python": RuntimeError("bug")})

    with pytest.raises(RuntimeError, match="bug"):
        run_backfill([STRIPE, OPENAI], store, github, now=lambda: NOW)
    assert [event.ref for event in store.load_events()] == ["c1", "c2", "c3"]


def test_only_selects_sources(tmp_path):
    github = both()
    run_backfill([STRIPE, OPENAI], Store(tmp_path), github, only=["openai-python"], now=lambda: NOW)
    assert [call["repository"] for call in github.calls] == ["openai/openai-python"]
