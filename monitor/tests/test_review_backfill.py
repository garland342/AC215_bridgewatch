"""Tests for backfill-reviews: older review records get their report and diff from GitHub.

No network and no App key: a stub App hands out tokens and
``httpx.MockTransport`` answers like GitHub's issues and pulls APIs.
"""

import json
from types import SimpleNamespace

import httpx

from bridgewatch_monitor.github import GitHubError
from bridgewatch_monitor.review_backfill import backfill_reviews

REPO = "someone/app"
PR_BODY = "Upstream changes:\n\nAnalyzed: someone/app at cf7c1250745e on 2026-12-14 05:45 UTC\n\nFix.\n\nVerdict: affected"
ISSUE_BODY = "Nothing breaks.\n\n**Verdict: not affected**"


class StubApp:
    def __init__(self, covered=(REPO,)):
        self.covered, self.minted = set(covered), []

    def installation_for(self, repository):
        if repository not in self.covered:
            raise GitHubError("not installed", 404)
        return 7

    def installation_token(self, installation_id, repository):
        self.minted.append(repository)
        return SimpleNamespace(token="t0ken")


def github(seen):
    def handler(request):
        seen.append(request.url.path)
        assert request.headers["Authorization"] == "Bearer t0ken"
        if request.url.path == f"/repos/{REPO}/issues/13":
            return httpx.Response(200, json={"body": PR_BODY})
        if request.url.path == f"/repos/{REPO}/issues/5":
            return httpx.Response(200, json={"body": ISSUE_BODY})
        if request.url.path == f"/repos/{REPO}/pulls/13/files":
            return httpx.Response(200, json=[{"filename": "app/a.py", "patch": "@@ -1 +1 @@\n-old\n+new"}])
        return httpx.Response(404, json={})
    return httpx.Client(transport=httpx.MockTransport(handler))


def record(url, **extra):
    return {"repository": url.split("/")[3] + "/" + url.split("/")[4], "change": "openai 3.36.0 → 3.68.0",
            "issue_url": url, "reported_at": "2026-12-14T05:45:41Z", **extra}


def outbox_with(tmp_path, shared, per_repo):
    outbox = tmp_path / "outbox"
    (outbox / "reports").mkdir(parents=True)
    (outbox / "reports.jsonl").write_text("".join(json.dumps(r) + "\n" for r in shared))
    (outbox / "reports" / "someone__app.jsonl").write_text("".join(json.dumps(r) + "\n" for r in per_repo))
    return outbox


def lines(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_old_records_get_the_report_verdict_commit_and_a_prs_diff(tmp_path):
    kept = record(f"https://github.com/{REPO}/issues/9", report="Saved already.", verdict="blocked")
    outbox = outbox_with(
        tmp_path,
        shared=[record(f"https://github.com/{REPO}/issues/5")],
        per_repo=[record(f"https://github.com/{REPO}/pull/13", kind="pull_request"), kept],
    )
    seen, app = [], StubApp()
    result = backfill_reviews(outbox, app, http=github(seen), log=lambda line: None)

    assert result.filled == 2 and result.skipped == [] and len(result.files_changed) == 2
    (issue,) = lines(outbox / "reports.jsonl")
    assert issue["report"] == ISSUE_BODY and issue["verdict"] == "not_affected" and issue["kind"] == "issue"
    assert issue["diff"] == [] and issue["backfilled"] is True
    pull, unchanged = lines(outbox / "reports" / "someone__app.jsonl")
    assert pull["verdict"] == "affected" and pull["commit"] == "cf7c1250745e" and pull["kind"] == "pull_request"
    assert pull["diff"] == [{"path": "app/a.py", "patch": "--- a/app/a.py\n+++ b/app/a.py\n@@ -1 +1 @@\n-old\n+new\n"}]
    assert unchanged == kept  # already had a report: untouched
    assert app.minted == [REPO]  # one token for the repository, reused
    assert f"/repos/{REPO}/issues/9" not in seen
    assert not list((outbox / "reports").glob("*.tmp"))

    # Running again changes nothing.
    again = backfill_reviews(outbox, app, http=github([]), log=lambda line: None)
    assert again.filled == 0 and again.files_changed == []


def test_repositories_without_the_app_are_skipped_and_a_dry_run_writes_nothing(tmp_path):
    other = "someone-else/private"
    outbox = outbox_with(tmp_path, shared=[record(f"https://github.com/{other}/issues/1")],
                         per_repo=[record(f"https://github.com/{REPO}/issues/5")])
    before = (outbox / "reports" / "someone__app.jsonl").read_text()
    result = backfill_reviews(outbox, StubApp(), http=github([]), dry_run=True, log=lambda line: None)
    assert result.filled == 1 and result.skipped == [f"{other}#1: the App is not installed"]
    assert (outbox / "reports" / "someone__app.jsonl").read_text() == before
