"""Pull requests from the hosted worker: the propose_edit tool, the GitHub API calls, the outbox flow.

The edit tool runs against real git checkouts in temporary folders; GitHub is
an ``httpx.MockTransport`` that records every call, so the order of the Git
Data API calls (tree, commit, branch, pull request) is checked exactly.
"""

import json
import os
import subprocess
from collections import Counter

import httpx
import pytest
from test_hosted import COMMIT, REPO, TOKEN, example

from bridgewatch_agent import pull_request
from bridgewatch_agent.edits import create_edit_tools, edit_instructions
from bridgewatch_agent.events import build_task_message, load_envelope
from bridgewatch_agent.hosted import Analysis, GitHubIssues, event_report, process_outbox
from bridgewatch_agent.pull_request import branch_name, changes_section


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def make_checkout(path, files=None, executable=()):
    """A committed git repository: what the worker's clone looks like."""
    path.mkdir(parents=True)
    git(path, "init", "-q")
    files = files or {
        "requirements.txt": "openai==3.36.1\nhttpx==0.28.0\n",
        "app/client.py": "client.responses.create(model=m, input=x)\nclient.responses.create(model=m, input=y)\n",
        "uv.lock": "# lock\n",
        ".github/workflows/ci.yml": "on: push\n",
    }
    for name, text in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(text)
    for name in executable:
        (path / name).chmod(0o755)
    git(path, "add", ".")
    git(path, "-c", "user.name=t", "-c", "user.email=t@example.org", "commit", "-qm", "initial")
    return path


# -- propose_edit ------------------------------------------------------------------


def test_accepted_edits_are_recorded_and_the_checkout_is_untouched(tmp_path):
    repo = make_checkout(tmp_path / "repo")
    propose_edit, changes = create_edit_tools(repo)

    assert propose_edit("requirements.txt", "openai==3.36.1", "openai==3.68.0") == {
        "accepted": True, "edit": 1, "path": "requirements.txt"}
    assert propose_edit("app/client.py", "input=x)", "input=x, store=False)")["accepted"]
    # A second edit to the same file matches the text after the first one.
    assert propose_edit("app/client.py", "input=x, store=False)", "input=x, store=True)")["accepted"]

    assert changes.files["requirements.txt"] == "openai==3.68.0\nhttpx==0.28.0\n"
    assert changes.files["app/client.py"].splitlines()[0] == "client.responses.create(model=m, input=x, store=True)"
    assert changes.modes == {"requirements.txt": "100644", "app/client.py": "100644"}
    assert changes.lock_files == ["uv.lock"] and changes.changes_dependency_file
    assert len(changes.edits) == 3
    # Nothing was written: the agent's read_file still sees the original.
    assert (repo / "requirements.txt").read_text().startswith("openai==3.36.1")
    assert not git(repo, "status", "--porcelain")


@pytest.mark.parametrize(("path", "before", "error"), [
    ("app/client.py", "client.responses.create", "occurs 2 times"),
    ("app/client.py", "not in the file", "before was not found"),
    ("app/client.py", "", "at least 1 character"),
    ("uv.lock", "# lock", "Lock files"),
    (".github/workflows/ci.yml", "push", "Restricted edit path"),
    ("../outside.txt", "x", "escapes the workspace"),
    ("missing.py", "x", "does not exist"),
])
def test_refused_edits_explain_what_to_fix(tmp_path, path, before, error):
    repo = make_checkout(tmp_path / "repo")
    propose_edit, changes = create_edit_tools(repo)
    assert error in propose_edit(path, before, "replacement")["error"]
    assert not changes.edits and not changes.files


def test_untracked_and_unchanged_edits_are_refused_without_losing_earlier_ones(tmp_path):
    repo = make_checkout(tmp_path / "repo")
    (repo / "scratch.py").write_text("x = 1\n")  # in the folder, but not tracked by git
    propose_edit, changes = create_edit_tools(repo)
    assert propose_edit("requirements.txt", "httpx==0.28.0", "httpx==0.28.1")["accepted"]

    assert "Not tracked by git" in propose_edit("scratch.py", "x = 1", "x = 2")["error"]
    assert "the same" in propose_edit("requirements.txt", "openai", "openai")["error"]
    assert changes.files == {"requirements.txt": "openai==3.36.1\nhttpx==0.28.1\n"}


def test_an_executable_file_keeps_its_mode(tmp_path):
    repo = make_checkout(tmp_path / "repo", {"run.sh": "echo old\n"}, executable=["run.sh"])
    propose_edit, changes = create_edit_tools(repo)
    propose_edit("run.sh", "old", "new")
    assert changes.modes == {"run.sh": "100755"} and not changes.lock_files
    assert not changes.changes_dependency_file


def test_the_prompts_ask_for_edits_only_when_the_tool_is_offered():
    envelope = load_envelope(json.dumps(example()))
    assert "propose_edit" not in build_task_message(envelope)
    with_edits = build_task_message(envelope, can_propose_edits=True)
    assert "\n".join(edit_instructions("4.")) in with_edits and "read-only tools" not in with_edits
    assert "not even a version bump" in with_edits


def test_every_release_of_a_package_shares_one_branch():
    analysis = Analysis(REPO, COMMIT, "report")
    first = event_report(load_envelope(json.dumps(example(ref="v3.68.0"))), analysis)
    later = event_report(load_envelope(json.dumps(example(ref="v3.69.0", event_id="e" * 64))), analysis)
    assert first.branch == later.branch == "bridgewatch/openai"


# -- branch and body -----------------------------------------------------------------


@pytest.mark.parametrize(("label", "branch"), [
    ("openai-v3.68.0", "bridgewatch/openai-v3.68.0"),
    ("weird name~^:..x", "bridgewatch/weird-name-.x"),
    ("pkg-1.0.lock", "bridgewatch/pkg-1.0"),
    ("...", "bridgewatch/change"),
])
def test_branch_names_are_safe_for_git(label, branch):
    assert branch_name(label) == branch


def test_the_changes_section_lists_files_and_asks_to_refresh_lock_files(tmp_path):
    repo = make_checkout(tmp_path / "repo")
    propose_edit, changes = create_edit_tools(repo)
    propose_edit("requirements.txt", "openai==3.36.1", "openai==3.68.0")
    text = "\n".join(changes_section(changes))
    assert "1 edit in `requirements.txt`" in text and "run `uv lock`" in text and "never merges" in text

    propose_edit2, code_only = create_edit_tools(repo)
    propose_edit2("app/client.py", "input=y)", "input=y, store=False)")
    text = "\n".join(changes_section(code_only))
    assert "version pin is unchanged" in text and "Lock files" not in text


# -- GitHub ---------------------------------------------------------------------------


class FakeGitHub:
    """Answers the calls ``pull_request.publish`` makes; records them in order."""

    def __init__(self, branch_exists=False, open_pr=None, issue=None, fail_on=None):
        self.branch_exists, self.open_pr, self.issue, self.fail_on = branch_exists, open_pr, issue, fail_on
        self.calls = []

    def handler(self, request):
        path, method = request.url.path, request.method
        body = json.loads(request.content) if request.content else None
        self.calls.append((method, path, body))
        if self.fail_on and self.fail_on in (method, path):
            return httpx.Response(502)
        api = f"/repos/{REPO}"
        routes = {
            ("GET", api): {"default_branch": "main"},
            ("GET", f"{api}/git/commits/{COMMIT}"): {"tree": {"sha": "basetree"}},
            ("POST", f"{api}/git/trees"): {"sha": "newtree"},
            ("POST", f"{api}/git/commits"): {"sha": "newcommit"},
            ("POST", f"{api}/git/refs"): {"ref": "x"},
            ("GET", f"{api}/pulls"): [self.open_pr] if self.open_pr else [],
            ("POST", f"{api}/pulls"): {"number": 9, "html_url": f"https://github.com/{REPO}/pull/9"},
            ("GET", f"{api}/issues"): [self.issue] if self.issue else [],
        }
        if (method, path) == ("POST", f"{api}/git/refs"):
            self.branch_exists = True
        if (method, path) == ("POST", f"{api}/pulls"):
            self.open_pr = {"number": 9}
        if path.startswith(f"{api}/git/ref/heads/"):
            return httpx.Response(200, json={"ref": "x"}) if self.branch_exists else httpx.Response(404)
        if method == "PATCH" and path.startswith(f"{api}/pulls/"):
            return httpx.Response(200, json={"html_url": f"https://github.com/{REPO}/pull/{path.rsplit('/', 1)[1]}"})
        if method in ("PATCH", "POST") and (path.startswith(f"{api}/git/refs/heads/") or "/issues/" in path):
            return httpx.Response(200, json={})
        if (method, path) in routes:
            return httpx.Response(201 if method == "POST" else 200, json=routes[(method, path)])
        return httpx.Response(404)

    def client(self):
        return GitHubIssues(TOKEN, transport=httpx.MockTransport(self.handler))

    def paths(self):
        return [(method, path.removeprefix(f"/repos/{REPO}")) for method, path, _ in self.calls]


def changes_for(tmp_path):
    repo = make_checkout(tmp_path / "repo")
    propose_edit, changes = create_edit_tools(repo)
    propose_edit("requirements.txt", "openai==3.36.1", "openai==3.68.0")
    return changes


def test_a_first_review_commits_on_a_new_branch_and_opens_a_pull_request(tmp_path):
    github = FakeGitHub()
    url, created = pull_request.publish(github.client(), REPO, COMMIT, "bridgewatch/openai-v3.68.0",
                                        changes_for(tmp_path), "Bridgewatch: openai v3.68.0", "report")
    assert (url, created) == (f"https://github.com/{REPO}/pull/9", True)
    assert github.paths() == [
        ("GET", ""), ("GET", f"/git/commits/{COMMIT}"), ("POST", "/git/trees"), ("POST", "/git/commits"),
        ("GET", "/git/ref/heads/bridgewatch/openai-v3.68.0"), ("POST", "/git/refs"), ("GET", "/pulls"),
        ("POST", "/pulls"),
    ]
    bodies = {path: body for _, path, body in github.calls}
    assert bodies[f"/repos/{REPO}/git/trees"] == {"base_tree": "basetree", "tree": [
        {"path": "requirements.txt", "mode": "100644", "type": "blob", "content": "openai==3.68.0\nhttpx==0.28.0\n"}]}
    commit = bodies[f"/repos/{REPO}/git/commits"]
    # No author: GitHub records the App's bot and marks the commit Verified.
    assert commit["parents"] == [COMMIT] and commit["tree"] == "newtree" and "author" not in commit
    assert bodies[f"/repos/{REPO}/git/refs"] == {"ref": "refs/heads/bridgewatch/openai-v3.68.0", "sha": "newcommit"}
    assert bodies[f"/repos/{REPO}/pulls"] == {"title": "Bridgewatch: openai v3.68.0", "head": "bridgewatch/openai-v3.68.0",
                                             "base": "main", "body": "report"}


def test_a_later_review_force_updates_the_branch_and_edits_the_open_pull_request(tmp_path):
    github = FakeGitHub(branch_exists=True, open_pr={"number": 4})
    url, created = pull_request.publish(github.client(), REPO, COMMIT, "bridgewatch/upgrades",
                                        changes_for(tmp_path), "t", "b")
    assert (url, created) == (f"https://github.com/{REPO}/pull/4", False)
    assert ("PATCH", "/git/refs/heads/bridgewatch/upgrades") in github.paths()
    assert ("PATCH", "/pulls/4") in github.paths() and ("POST", "/pulls") not in github.paths()
    ref_update = next(body for method, path, body in github.calls if method == "PATCH" and "/git/refs/" in path)
    assert ref_update == {"sha": "newcommit", "force": True}


def test_the_earlier_issue_is_closed_in_favor_of_the_pull_request():
    github = FakeGitHub(issue={"number": 5, "state": "open", "body": "<!-- m -->"})
    pull_request.close_superseded_issue(github.client(), REPO, "<!-- m -->", "https://github.com/x/pull/9")
    assert github.paths()[-2:] == [("POST", "/issues/5/comments"), ("PATCH", "/issues/5")]
    assert github.calls[-1][2] == {"state": "closed", "state_reason": "completed"}

    closed = FakeGitHub(issue={"number": 5, "state": "closed", "body": "<!-- m -->"})
    pull_request.close_superseded_issue(closed.client(), REPO, "<!-- m -->", "u")
    assert closed.paths() == [("GET", "/issues")]


def test_failing_to_close_the_earlier_issue_is_only_a_warning(capsys):
    github = FakeGitHub(issue={"number": 5, "state": "open", "body": "m"}, fail_on="PATCH")
    pull_request.close_superseded_issue(github.client(), REPO, "m", "u")  # does not raise
    assert "could not close the earlier issue" in capsys.readouterr().err


# -- the outbox, end to end -------------------------------------------------------------


def git_cloner():
    def clone(repository, token, destination):
        make_checkout(destination)
        return COMMIT
    return clone


def editing_runner(edits):
    """An agent that calls propose_edit for each (path, before, after) and reports."""
    async def run(task, workspace, tools=()):
        propose_edit = next(tool for tool in tools if tool.__name__ == "propose_edit")
        for edit in edits:
            assert propose_edit(*edit).get("accepted"), edit
        return "**Affected**: responses.create needs store=.", Counter({"propose_edit": len(edits)})
    return run


PIN = ("requirements.txt", "openai==3.36.1", "openai==3.42.0")
CODE = ("app/client.py", "input=x)", "input=x, store=False)")


def queue(outbox, name, **event_changes):
    outbox.mkdir(exist_ok=True)
    path = outbox / name
    path.write_text(json.dumps({"repository": REPO, "envelope": example(**event_changes)}))
    return path


def test_a_review_with_code_edits_becomes_a_pull_request_and_is_recorded(tmp_path):
    outbox = tmp_path / "outbox"
    queue(outbox, "a.json")
    github = FakeGitHub()

    results = process_outbox(outbox, lambda repository: TOKEN, issues_for=lambda token: github.client(),
                             runner=editing_runner([PIN, CODE]), cloner=git_cloner())

    assert results[0].outcome == "reported" and "opened pull request" in results[0].detail
    pr_body = next(body for method, path, body in github.calls if (method, path) == ("POST", f"/repos/{REPO}/pulls"))
    assert "**Proposed changes:** 2 edits in `requirements.txt`, `app/client.py`" in pr_body["body"]
    assert pr_body["head"] == "bridgewatch/openai"
    record = json.loads(next((outbox / "reports").glob("*.jsonl")).read_text().splitlines()[-1])
    assert record["kind"] == "pull_request" and record["issue_url"].endswith("/pull/9")
    # The proposed change is kept as a diff per file, for the dashboard's review page.
    patches = {item["path"]: item["patch"] for item in record["diff"]}
    assert set(patches) == {"requirements.txt", "app/client.py"}
    assert patches["requirements.txt"].startswith("--- a/requirements.txt\n+++ b/requirements.txt\n")
    assert "\n-openai==" in patches["requirements.txt"] and "\n+openai==" in patches["requirements.txt"]
    assert (outbox / "done" / "a.json").exists()


def test_a_second_release_of_the_same_package_updates_the_open_pull_request(tmp_path):
    outbox = tmp_path / "outbox"
    first = queue(outbox, "a.json")
    second = queue(outbox, "b.json", ref="v3.43.0", title="v3.43.0", event_id="e" * 64)
    os.utime(first, (1, 1))  # handled oldest first
    os.utime(second, (2, 2))
    github = FakeGitHub()

    results = process_outbox(outbox, lambda repository: TOKEN, issues_for=lambda token: github.client(),
                             runner=editing_runner([PIN, CODE]), cloner=git_cloner())

    assert [result.detail.split(" http")[0] for result in results] == [
        "opened pull request", "updated pull request"]
    assert github.paths().count(("POST", "/pulls")) == 1
    assert ("PATCH", "/git/refs/heads/bridgewatch/openai") in github.paths()
    retitled = next(body for method, path, body in github.calls if (method, path) == ("PATCH", f"/repos/{REPO}/pulls/9"))
    assert retitled["title"] == "Bridgewatch: openai release v3.43.0"


@pytest.mark.parametrize("edits", [[], [PIN]], ids=["no edits", "only a version bump"])
def test_a_review_without_code_edits_becomes_an_issue(tmp_path, edits):
    outbox = tmp_path / "outbox"
    queue(outbox, "a.json")
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json=[])
        return httpx.Response(201, json={"number": 7, "html_url": f"https://github.com/{REPO}/issues/7"})

    results = process_outbox(outbox, lambda repository: TOKEN,
                             issues_for=lambda token: GitHubIssues(token, transport=httpx.MockTransport(handler)),
                             runner=editing_runner(edits), cloner=git_cloner())
    assert "opened issue" in results[0].detail and ("POST", f"/repos/{REPO}/issues") in calls
    assert json.loads(next((outbox / "reports").glob("*.jsonl")).read_text())["kind"] == "issue"


def test_a_pull_request_failure_keeps_the_message_for_a_retry(tmp_path):
    outbox = tmp_path / "outbox"
    queue(outbox, "a.json")
    github = FakeGitHub(fail_on="POST")
    results = process_outbox(outbox, lambda repository: TOKEN, issues_for=lambda token: github.client(),
                             runner=editing_runner([PIN, CODE]), cloner=git_cloner())
    assert results[0].outcome == "retry" and (outbox / "a.json").exists()
