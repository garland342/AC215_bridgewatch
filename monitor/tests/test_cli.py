"""Tests for the command line.

``main`` is called directly with a list of arguments, the way the installed
``bridgewatch-monitor`` command calls it. The registry and the GitHub client
are replaced with small fakes so the output is predictable and nothing
touches the network.
"""

import pytest

from bridgewatch_monitor import cli
from bridgewatch_monitor.github import Commit, GitHubError, HistoryResult, ListResult, RateLimitExceeded, Release
from bridgewatch_monitor.models import Source, Stream
from bridgewatch_monitor.registry import RegistryError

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


def changed(items, found_until_sha=True):
    return ListResult(200, False, 'W/"new"', tuple(items), found_until_sha, 1500, 1, 4990)


NOT_MODIFIED = ListResult(304, True, 'W/"new"', (), True, 0, 1, 4990)


def commit(sha):
    return Commit(sha, f"Update {sha}", "2026-10-03T12:00:00Z", f"https://github.com/stripe/openapi/commit/{sha}")


def release(release_id, tag):
    return Release(release_id, tag, tag, "2026-10-03T00:00:00Z", False, f"https://github.com/o/r/releases/tag/{tag}")


class FakeGitHub:
    """Stands in for ``GitHubClient``: one answer (or exception) per repository."""

    def __init__(self, answers):
        self.answers = answers
        self.calls = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        pass

    def list_commits(self, repository, path, *, etag=None, until_sha=None):
        return self._answer(repository)

    def list_releases(self, repository, *, etag=None):
        return self._answer(repository)

    def _answer(self, repository):
        self.calls += 1
        answer = self.answers[repository]
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
def run(monkeypatch, tmp_path):
    """Return a function that runs ``bridgewatch-monitor check`` against fakes.

    Each call takes GitHub's answers per repository and returns
    ``(exit_code, fake_github)``. All calls in one test share a data folder.
    """
    monkeypatch.setattr(cli, "load_sources", lambda: [STRIPE, OPENAI])

    def run_command(answers, *extra_args):
        github = FakeGitHub(answers)
        monkeypatch.setattr(cli.GitHubClient, "from_env", classmethod(lambda cls: github))
        code = cli.main(["check", "--data-dir", str(tmp_path), *extra_args])
        return code, github

    return run_command


def baseline(run):
    """Record a baseline for both streams, so the next run can find changes."""
    run({"stripe/openapi": changed([commit("c1")]), "openai/openai-python": changed([release(1, "v1.0.0")])})


def test_first_run_prints_baselines(run, capsys, tmp_path):
    code, _ = run({"stripe/openapi": changed([commit("c1")]), "openai/openai-python": changed([])})
    out = capsys.readouterr().out

    assert code == cli.EXIT_OK
    assert "stripe-openapi:commits:latest/openapi.spec3.json  baseline recorded" in out
    assert "openai-python:releases                            baseline recorded" in out
    assert "2 streams checked: 0 new events, 0 errors." in out
    assert "GitHub requests left this hour: 4990." in out
    assert (tmp_path / "state.json").exists()  # --data-dir was used


def test_changes_and_gaps_are_reported_and_still_succeed(run, capsys):
    baseline(run)
    capsys.readouterr()
    code, _ = run(
        {
            "stripe/openapi": changed([commit("c3"), commit("c2")], found_until_sha=False),
            "openai/openai-python": NOT_MODIFIED,
        }
    )
    out = capsys.readouterr().out

    assert code == cli.EXIT_OK  # a gap is a warning about the data, not a failed run
    assert "2 new  (gap: some changes may be missing)" in out
    assert "openai-python:releases                            not modified" in out
    assert "2 streams checked: 2 new events, 0 errors." in out


def test_page_changed_without_new_items(run, capsys):
    baseline(run)
    capsys.readouterr()
    run({"stripe/openapi": NOT_MODIFIED, "openai/openai-python": changed([release(1, "v1.0.0")])})
    assert "openai-python:releases                            no new changes" in capsys.readouterr().out


def test_stream_error_exits_1(run, capsys):
    baseline(run)
    capsys.readouterr()
    code, _ = run(
        {
            "stripe/openapi": GitHubError("GET /repos/stripe/openapi/commits failed after 3 attempts", 502),
            "openai/openai-python": NOT_MODIFIED,
        }
    )
    out = capsys.readouterr().out

    assert code == cli.EXIT_FAILED
    assert "ERROR  GET /repos/stripe/openapi/commits failed after 3 attempts" in out
    assert "2 streams checked: 0 new events, 1 error." in out


def test_rate_limit_exits_1_and_says_what_was_skipped(run, capsys):
    code, github = run(
        {
            "stripe/openapi": RateLimitExceeded("GitHub rate limit reached (403)", 403, "2026-10-17T16:40:41Z"),
            "openai/openai-python": NOT_MODIFIED,
        }
    )
    out = capsys.readouterr().out

    assert code == cli.EXIT_FAILED
    assert github.calls == 1
    assert "Stopped early: GitHub rate limit reached (resets at 2026-10-17T16:40:41Z); 1 stream not checked." in out


def test_only_limits_the_run(run, capsys):
    code, github = run({"openai/openai-python": changed([])}, "--only", "openai-python")
    assert code == cli.EXIT_OK
    assert github.calls == 1
    assert "1 stream checked" in capsys.readouterr().out


def test_unknown_only_id_exits_2_before_any_request(run, capsys):
    code, github = run({}, "--only", "stripe-openpai")
    err = capsys.readouterr().err

    assert code == cli.EXIT_CONFIG
    assert github.calls == 0
    assert "error: unknown source id(s) stripe-openpai; known ids: stripe-openapi, openai-python" in err


def test_corrupt_state_exits_2_with_one_line_message(run, capsys, tmp_path):
    (tmp_path / "state.json").write_text("{not json")
    code, github = run({})
    err = capsys.readouterr().err

    assert code == cli.EXIT_CONFIG
    assert github.calls == 0
    assert err.startswith("error: ") and "state.json is not valid JSON" in err
    assert "Traceback" not in err


def test_broken_registry_exits_2(monkeypatch, capsys):
    def broken():
        raise RegistryError("sources[0].streams[0]: commits streams require a 'path'")

    monkeypatch.setattr(cli, "load_sources", broken)
    assert cli.main(["check"]) == cli.EXIT_CONFIG
    assert "commits streams require a 'path'" in capsys.readouterr().err


def test_missing_command_is_a_usage_error(capsys):
    with pytest.raises(SystemExit) as caught:
        cli.main([])
    assert caught.value.code == 2
    assert "usage: bridgewatch-monitor" in capsys.readouterr().err


# -- backfill ----------------------------------------------------------------


class FakeHistoryClient(FakeGitHub):
    """Adds the history methods backfill uses; ``answers`` hold HistoryResults."""

    def __init__(self, answers):
        super().__init__(answers)
        self.since = []

    def history_commits(self, repository, path, *, since=None):
        self.since.append(since)
        return self._answer(repository)

    def history_releases(self, repository, *, since=None):
        self.since.append(since)
        return self._answer(repository)


def run_backfill_command(monkeypatch, tmp_path, answers, *extra_args):
    monkeypatch.setattr(cli, "load_sources", lambda: [STRIPE, OPENAI])
    github = FakeHistoryClient(answers)
    monkeypatch.setattr(cli.GitHubClient, "from_env", classmethod(lambda cls: github))
    code = cli.main(["backfill", "--data-dir", str(tmp_path), *extra_args])
    return code, github


def test_backfill_reports_each_stream(monkeypatch, tmp_path, capsys):
    answers = {
        "stripe/openapi": HistoryResult((commit("c2"), commit("c1")), complete=False, requests=1, bytes=10),
        "openai/openai-python": HistoryResult((release(1, "v1.0.0"),), complete=True, requests=1, bytes=10),
    }
    code, github = run_backfill_command(monkeypatch, tmp_path, answers, "--since", "2025-01-01")
    out = capsys.readouterr().out

    assert code == cli.EXIT_OK  # incomplete history is a warning, not a failure
    assert github.since == ["2025-01-01T00:00:00Z"] * 2  # date turned into the stored format
    assert "stripe-openapi:commits:latest/openapi.spec3.json  2 new  (2 in history)  (incomplete" in out
    assert "openai-python:releases                            1 new  (1 in history)" in out
    assert "2 streams backfilled: 3 new events recorded, 0 errors." in out


def test_backfill_error_exits_1(monkeypatch, tmp_path, capsys):
    answers = {
        "stripe/openapi": GitHubError("server error", 502),
        "openai/openai-python": HistoryResult((), complete=True, requests=1, bytes=10),
    }
    code, _ = run_backfill_command(monkeypatch, tmp_path, answers)
    assert code == cli.EXIT_FAILED
    assert "ERROR  server error" in capsys.readouterr().out


def test_backfill_rejects_a_bad_date(capsys):
    with pytest.raises(SystemExit) as caught:
        cli.main(["backfill", "--since", "Jan 2025"])
    assert caught.value.code == 2
    assert "'Jan 2025' is not a date like 2025-01-01" in capsys.readouterr().err


def test_backfill_unknown_only_exits_2(monkeypatch, tmp_path, capsys):
    code, github = run_backfill_command(monkeypatch, tmp_path, {}, "--only", "nope")
    assert code == cli.EXIT_CONFIG
    assert github.calls == 0
    assert "unknown source id(s) nope" in capsys.readouterr().err


# -- manifest ----------------------------------------------------------------


def test_manifest_command_reports_and_writes(monkeypatch, tmp_path, capsys):
    from bridgewatch_monitor.check import make_event
    from bridgewatch_monitor.github import RepoFile
    from bridgewatch_monitor.models import DocumentRule
    from bridgewatch_monitor.store import Store

    stripe = Source(
        id="stripe-openapi", integration="stripe", source_kind="openapi_spec", repository="stripe/openapi",
        streams=(
            Stream("commits", "latest/openapi.spec3.json",
                   documents=(DocumentRule("latest", ("openapi.spec3.json",), "openapi_json"),)),
            Stream("commits", "openapi/spec3.json"),
        ),
    )
    monkeypatch.setattr(cli, "load_sources", lambda: [stripe])
    Store(tmp_path).append_events([make_event(stripe, stripe.streams[0], commit("c9"), detected_at="2026-10-17T20:00:00Z")])

    class Repo(FakeGitHub):
        def list_directory(self, repository, path, ref):
            self.calls += 1
            return (RepoFile("openapi.spec3.json", "latest/openapi.spec3.json", "file", "blob9", 4_663_536),)

    repo = Repo({})
    monkeypatch.setattr(cli.GitHubClient, "from_env", classmethod(lambda cls: repo))

    assert cli.main(["manifest", "--data-dir", str(tmp_path)]) == cli.EXIT_OK
    out = capsys.readouterr().out
    assert "stripe-openapi:commits:latest/openapi.spec3.json  1 document  (1 version checked, 0 unchanged)" in out
    assert "stripe-openapi:commits:openapi/spec3.json         watch only (no documents configured)" in out
    assert "Wrote 1 document version to " in out

    assert cli.main(["manifest", "--data-dir", str(tmp_path)]) == cli.EXIT_OK
    assert "Nothing new for ingestion; no manifest written." in capsys.readouterr().out


def test_manifest_error_exits_1(monkeypatch, tmp_path, capsys):
    from bridgewatch_monitor.check import make_event
    from bridgewatch_monitor.models import DocumentRule
    from bridgewatch_monitor.store import Store

    stripe = Source(
        id="stripe-openapi", integration="stripe", source_kind="openapi_spec", repository="stripe/openapi",
        streams=(Stream("commits", "latest/x.json", documents=(DocumentRule("latest", ("x.json",), "openapi_json"),)),),
    )
    monkeypatch.setattr(cli, "load_sources", lambda: [stripe])
    Store(tmp_path).append_events([make_event(stripe, stripe.streams[0], commit("c9"), detected_at="2026-10-17T20:00:00Z")])

    class Repo(FakeGitHub):
        def list_directory(self, repository, path, ref):
            raise GitHubError("server error", 502)

    monkeypatch.setattr(cli.GitHubClient, "from_env", classmethod(lambda cls: Repo({})))
    assert cli.main(["manifest", "--data-dir", str(tmp_path)]) == cli.EXIT_FAILED
    out = capsys.readouterr().out
    assert "ERROR  server error" in out
    assert "1 stream failed; rerun later" in out
