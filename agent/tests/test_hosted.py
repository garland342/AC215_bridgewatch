"""Tests for the hosted analysis worker (bridgewatch-agent-analyze).

Nothing here touches the network, git or a model: cloning goes through a
fake ``run``, the agent through a stub runner, GitHub through
``httpx.MockTransport``.
"""

import base64
import io
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from bridgewatch_agent.events import EnvelopeError, load_envelope
from bridgewatch_agent.hosted import (
    MAX_REPORT_CHARS,
    Analysis,
    GitHubIssues,
    WorkerError,
    analyze_repository,
    clone_repository,
    issue_body,
    issue_marker,
    issue_title,
    main,
    process_outbox,
)

EXAMPLE = Path(__file__).resolve().parents[2] / "contracts" / "examples" / "openai-python-release.json"
REPO = "example-org/app"
TOKEN = "ghp_secretvalue"
COMMIT = "c0ffee" + "0" * 34


def example(**event_changes):
    data = json.loads(EXAMPLE.read_text(encoding="utf-8"))
    data["event"].update(event_changes)
    return data


def envelope(**event_changes):
    return load_envelope(json.dumps(example(**event_changes)))


def fake_cloner(seen):
    def clone(repository, token, destination):
        destination.mkdir(parents=True)
        (destination / "requirements.txt").write_text("openai==3.36.1\n")
        seen["workspace"] = destination
        return COMMIT
    return clone


def fake_runner(report="**Affected** by 3.37.0 at app/decisions.py:10.", seen=None):
    async def run(task, workspace):
        if seen is not None:
            seen["task"], seen["files"] = task, sorted(p.name for p in workspace.iterdir())
        return report, Counter({"search_code": 2, "search_documentation": 3})
    return run


# -- clone ----------------------------------------------------------------------


def test_clone_keeps_the_token_out_of_the_command_and_url(tmp_path):
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs.get("env")))
        stdout = COMMIT + "\n" if "rev-parse" in command else ""
        return type("Done", (), {"returncode": 0, "stdout": stdout, "stderr": ""})()

    assert clone_repository(REPO, TOKEN, tmp_path / "repo", run=run) == COMMIT

    (clone_command, env), _ = calls
    assert clone_command[:4] == ["git", "clone", "--depth", "1"]
    assert "https://github.com/example-org/app.git" in clone_command
    assert all(TOKEN not in part for part in clone_command)
    header = env["GIT_CONFIG_VALUE_0"]
    assert header.startswith("AUTHORIZATION: basic ")
    assert base64.b64decode(header.split()[-1]).decode() == f"x-access-token:{TOKEN}"
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_clone_failure_and_bad_names_are_reported_without_the_token(tmp_path):
    def run(command, **kwargs):
        return type("Done", (), {"returncode": 128, "stdout": "", "stderr": "fatal: repository not found"})()

    with pytest.raises(WorkerError, match="repository not found") as error:
        clone_repository(REPO, TOKEN, tmp_path / "repo", run=run)
    assert TOKEN not in str(error.value)
    with pytest.raises(ValueError, match="not a GitHub repository"):
        clone_repository("../etc", TOKEN, tmp_path / "repo", run=run)


# -- analysis --------------------------------------------------------------------


def test_the_agent_reads_the_clone_which_is_deleted_afterwards():
    seen = {}
    analysis, reason = analyze_repository(envelope(), REPO, TOKEN, runner=fake_runner(seen=seen),
                                          cloner=fake_cloner(seen))
    assert reason == ""
    assert analysis.commit == COMMIT and analysis.repository == REPO
    assert seen["files"] == ["requirements.txt"]  # the agent's workspace was the clone
    assert "release v3.42.0" in seen["task"]  # the usual task message
    assert not seen["workspace"].exists()


def test_a_failed_agent_run_is_retryable_and_still_deletes_the_clone():
    seen = {}

    async def broken(task, workspace):
        raise RuntimeError("429 RESOURCE_EXHAUSTED")

    with pytest.raises(WorkerError, match="RESOURCE_EXHAUSTED"):
        analyze_repository(envelope(), REPO, TOKEN, runner=broken, cloner=fake_cloner(seen))
    assert not seen["workspace"].exists()


def test_trigger_rules_apply_before_cloning():
    def never(*args):
        raise AssertionError("must not clone")

    analysis, reason = analyze_repository(envelope(ref="v4.0.0-beta.1", prerelease=True), REPO, TOKEN,
                                          runner=fake_runner(), cloner=never)
    assert analysis is None and "prerelease" in reason
    with pytest.raises(EnvelopeError, match="backfill"):
        analyze_repository(envelope(origin="backfill"), REPO, TOKEN, runner=fake_runner(), cloner=never)


# -- issue --------------------------------------------------------------------------


def test_issue_carries_the_marker_change_commit_and_report():
    loaded = envelope()
    analysis = Analysis(REPO, COMMIT, "Report text", Counter({"read_file": 1}))
    body = issue_body(loaded, analysis, now=datetime(2026, 12, 1, tzinfo=UTC))
    assert body.startswith(issue_marker(loaded))
    assert "release v3.42.0" in body and COMMIT[:12] in body and "Report text" in body
    assert "read_file ×1" in body and "2026-12-01" in body
    assert issue_title(loaded) == "BridgeWatch: openai release v3.42.0"

    long = issue_body(loaded, Analysis(REPO, COMMIT, "x" * (MAX_REPORT_CHARS + 10)))
    assert "_(report truncated)_" in long and len(long) < 65_536


class FakeGitHub:
    def __init__(self, issues=(), fail=None):
        self.issues, self.fail, self.calls = list(issues), fail, []

    def handler(self, request):
        self.calls.append((request.method, request.url.path))
        if self.fail:
            return httpx.Response(self.fail)
        if request.method == "GET":
            return httpx.Response(200, json=self.issues)
        number = 7 if request.method == "POST" else int(request.url.path.rsplit("/", 1)[1])
        return httpx.Response(201 if request.method == "POST" else 200,
                              json={"number": number, "html_url": f"https://github.com/{REPO}/issues/{number}"})

    def client(self):
        return GitHubIssues(TOKEN, transport=httpx.MockTransport(self.handler))


def test_first_report_opens_an_issue_and_the_next_updates_it():
    marker = issue_marker(envelope())
    github = FakeGitHub()
    assert github.client().report(REPO, "t", "b", marker) == (f"https://github.com/{REPO}/issues/7", True)
    assert github.calls[-1] == ("POST", f"/repos/{REPO}/issues")

    github = FakeGitHub(issues=[
        {"number": 3, "body": marker, "pull_request": {}},  # a pull request quoting it: not ours
        {"number": 5, "body": f"{marker}\nold report"},
    ])
    assert github.client().report(REPO, "t", "b", marker) == (f"https://github.com/{REPO}/issues/5", False)
    assert github.calls[-1] == ("PATCH", f"/repos/{REPO}/issues/5")


def test_github_errors_are_retryable_with_a_hint():
    with pytest.raises(WorkerError, match="410 .issues are disabled"):
        FakeGitHub(fail=410).client().report(REPO, "t", "b", "marker")


# -- outbox -------------------------------------------------------------------------


def write_message(outbox, name, **event_changes):
    outbox.mkdir(exist_ok=True)
    path = outbox / name
    path.write_text(json.dumps({"repository": REPO, "envelope": example(**event_changes)}), encoding="utf-8")
    return path


def test_outbox_messages_are_reported_skipped_rejected_or_kept_for_retry(tmp_path):
    outbox = tmp_path / "outbox"
    write_message(outbox, "a.json")
    write_message(outbox, "b.json", ref="v4.0.0-beta.1", prerelease=True)
    write_message(outbox, "c.json", origin="backfill")
    (outbox / "d.json").write_text("{broken", encoding="utf-8")

    results = process_outbox(outbox, TOKEN, FakeGitHub().client(), runner=fake_runner(), cloner=fake_cloner({}))

    outcomes = {result.path.name: result.outcome for result in results}
    assert outcomes == {"a.json": "reported", "b.json": "skipped", "c.json": "invalid", "d.json": "invalid"}
    assert sorted(p.name for p in (outbox / "done").iterdir()) == ["a.json", "b.json"]
    (report,) = [json.loads(line) for line in (outbox / "reports.jsonl").read_text().splitlines()]
    assert report["repository"] == REPO and report["change"] == "openai release v3.42.0"
    assert report["issue_url"] == f"https://github.com/{REPO}/issues/7" and report["opened"] is True
    assert sorted(p.name for p in (outbox / "failed").iterdir()) == ["c.json", "d.json"]
    assert list(outbox.glob("*.json")) == []


def test_transient_failures_stay_in_the_outbox(tmp_path):
    outbox = tmp_path / "outbox"
    write_message(outbox, "a.json")
    results = process_outbox(outbox, TOKEN, FakeGitHub(fail=503).client(), runner=fake_runner(),
                             cloner=fake_cloner({}))
    assert results[0].outcome == "retry" and (outbox / "a.json").exists()


def test_without_issues_the_report_is_printed(tmp_path):
    outbox = tmp_path / "outbox"
    write_message(outbox, "a.json")
    out = io.StringIO()
    (result,) = process_outbox(outbox, TOKEN, None, runner=fake_runner(), cloner=fake_cloner({}), out=out)
    assert result.outcome == "printed" and "**Affected** by 3.37.0" in out.getvalue()
    assert (outbox / "a.json").exists()  # a preview leaves the message for the real run


def test_command_needs_the_token(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("BRIDGEWATCH_REPO_TOKEN", raising=False)
    assert main(["--outbox", str(tmp_path)]) == 2
    assert "BRIDGEWATCH_REPO_TOKEN" in capsys.readouterr().err
    monkeypatch.setenv("BRIDGEWATCH_REPO_TOKEN", TOKEN)
    assert main(["--outbox", str(tmp_path / "missing")]) == 0
