"""Tests for the repository and review pages' endpoints (GET /repositories/...)."""

import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from bridgewatch_rag import registry
from bridgewatch_rag.main import app
from bridgewatch_rag.repositories import covered, governing_review, package_status, read_repository, read_review
from bridgewatch_rag.subscriptions import read_subscriptions

REPO = "someone/app"
ENTRY = {
    "repository": REPO, "integrations": ["openai", "pydantic", "fastapi", "requests", "mystery"],
    "since": "2026-12-01T00:00:00Z", "installation_id": 7, "assumed": ["requests"],
    "versions": {"openai": "3.36.0", "pydantic": "2.13.5", "fastapi": "0.168.0", "requests": "2.32.5"},
}
SOURCES = {"sources": [
    {"integration": "openai", "repository": "openai/openai-python", "packages": [{"ecosystem": "pypi", "name": "openai"}]},
    {"integration": "pydantic", "repository": "pydantic/pydantic", "packages": [{"ecosystem": "pypi", "name": "pydantic"}]},
    {"integration": "fastapi", "repository": "fastapi/fastapi", "packages": [{"ecosystem": "pypi", "name": "fastapi"}]},
    {"integration": "requests", "repository": "psf/requests", "packages": [{"ecosystem": "pypi", "name": "requests"}]},
]}
LATEST = {("pypi", "openai"): "3.68.0", ("pypi", "pydantic"): "2.14.4", ("pypi", "fastapi"): "0.168.0",
          ("pypi", "requests"): "2.33.0"}


def record(when, change, kind="issue", **extra):
    number = when[8:10]
    return {"repository": REPO, "event_id": f"e{when}", "change": change, "kind": kind, "opened": True,
            "issue_url": f"https://github.com/{REPO}/{'pull' if kind == 'pull_request' else 'issues'}/{number}",
            "reported_at": when, **extra}


@pytest.fixture
def files(tmp_path, monkeypatch):
    subscribers = tmp_path / "subscribers.json"
    subscribers.write_text(json.dumps({"subscribers": [ENTRY]}))
    sources = tmp_path / "sources.json"
    sources.write_text(json.dumps(SOURCES))
    outbox = tmp_path / "outbox"
    (outbox / "reports").mkdir(parents=True)
    # An older review in the shared file (no upgrades, no verdict: read from its description).
    (outbox / "reports.jsonl").write_text(json.dumps(record("2026-12-02T10:00:00Z", "openai release v3.60.0")) + "\n")
    # Newer reviews in the repository's own file.
    lines = [
        record("2026-12-10T10:00:00Z", "openai 3.36.0 → 3.68.0, pydantic 2.13.5 → 2.14.4", "pull_request",
               verdict="affected", report="## Report\nopenai breaks.\n\nVerdict: affected", commit="abc123",
               tool_calls={"read_file": 3},
               diff=[{"path": "app/a.py", "patch": "--- a/app/a.py\n+++ b/app/a.py\n@@\n-old\n+new\n"}],
               upgrades=[{"integration": "openai", "to": "3.68.0"}, {"integration": "pydantic", "to": "2.14.4"}]),
        record("2026-12-11T10:00:00Z", "pydantic 2.13.5 → 2.14.4", verdict="not_affected", report="Fine.",
               upgrades=[{"integration": "pydantic", "from": "2.13.5", "to": "2.14.4"}]),
    ]
    (outbox / "reports" / "someone__app.jsonl").write_text("\n".join(json.dumps(line) for line in lines) + "\n")
    monkeypatch.setattr("bridgewatch_rag.config.SUBSCRIBERS_PATH", subscribers)
    monkeypatch.setattr("bridgewatch_rag.config.SUBSCRIPTION_REPORTS_PATH", outbox / "reports.jsonl")
    monkeypatch.setattr("bridgewatch_rag.config.SOURCES_PATH", sources)
    return subscribers, outbox / "reports.jsonl", sources


def page(files, lookup=lambda ecosystem, name: LATEST.get((ecosystem, name))):
    subscribers, reports, sources = files
    return read_repository("someone", "app", subscribers_path=subscribers, reports_path=reports,
                           sources_path=sources, lookup=lookup)


def test_each_package_shows_pinned_latest_and_its_status(files):
    result = page(files)
    rows = {row["integration"]: row for row in result["packages"]}

    assert result["repository"] == REPO and result["app_connected"] is True
    assert rows["openai"]["status"] == "affected"  # its newest review opened a PR
    assert rows["openai"]["review"]["kind"] == "pull_request" and rows["openai"]["latest"] == "3.68.0"
    assert rows["pydantic"]["status"] == "not_affected"  # the newer review said so
    assert rows["fastapi"]["status"] == "up_to_date"
    assert rows["requests"]["status"] == "update_available" and rows["requests"]["assumed"] is True
    assert rows["mystery"]["status"] == "unknown" and rows["mystery"]["ecosystem"] is None
    assert rows["openai"]["upstream"] == "openai/openai-python"


def test_the_history_lists_every_review_newest_first_without_the_detail(files):
    reviews = page(files)["reviews"]
    assert [r["change"] for r in reviews] == [
        "pydantic 2.13.5 → 2.14.4", "openai 3.36.0 → 3.68.0, pydantic 2.13.5 → 2.14.4", "openai release v3.60.0"]
    assert all("report" not in r and "diff" not in r for r in reviews)
    assert [r["has_detail"] for r in reviews] == [True, True, False]  # the old shared-file record has no report


def test_a_review_returns_its_report_and_diff(files):
    subscribers, reports, _ = files
    pr = page(files)["reviews"][1]
    detail = read_review("someone", "app", pr["id"], subscribers_path=subscribers, reports_path=reports)
    assert detail["report"].startswith("## Report") and detail["verdict"] == "affected"
    assert detail["diff"][0]["path"] == "app/a.py" and detail["tool_calls"] == {"read_file": 3}
    with pytest.raises(HTTPException) as missing:
        read_review("someone", "app", "0" * 16, subscribers_path=subscribers, reports_path=reports)
    assert missing.value.status_code == 404


def test_unknown_or_malformed_repositories_are_refused(files):
    subscribers, reports, sources = files
    with pytest.raises(HTTPException) as unknown:
        read_repository("someone", "other", subscribers_path=subscribers, reports_path=reports, sources_path=sources)
    assert unknown.value.status_code == 404
    with pytest.raises(HTTPException) as bad:
        read_repository("some one", "app", subscribers_path=subscribers, reports_path=reports, sources_path=sources)
    assert bad.value.status_code == 400


def test_endpoints_over_http(files, monkeypatch):
    monkeypatch.setattr("bridgewatch_rag.repositories.latest_version", lambda e, n: LATEST.get((e, n)))
    client = TestClient(app)
    response = client.get("/repositories/someone/app")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    review = response.json()["reviews"][0]["id"]
    assert client.get(f"/repositories/someone/app/reviews/{review}").json()["report"] == "Fine."
    assert client.get("/repositories/someone/nope").status_code == 404


def test_subscriptions_read_the_per_repository_files_too(files):
    subscribers, reports, sources = files
    (subscription,) = read_subscriptions(subscribers, reports, sources)["subscriptions"]
    assert subscription["reports"][0]["change"] == "pydantic 2.13.5 → 2.14.4"
    assert subscription["reports"][0]["id"] and "report" not in subscription["reports"][0]
    assert len(subscription["reports"]) == 3


@pytest.mark.parametrize(("change", "expected"), [
    ("openai release v3.68.0", {"openai": "3.68.0"}),
    ("openai 3.36.0 → 3.68.0, pydantic 2.13.5 → 2.14.4", {"openai": "3.68.0", "pydantic": "2.14.4"}),
    ("stripe commit 0dcd904", {}),
])
def test_older_records_say_what_they_covered_in_their_description(change, expected):
    assert covered({"change": change}) == expected


@pytest.mark.parametrize(("pinned", "latest", "review", "reviewed_to", "reviewing", "status"), [
    ("1.0", "2.0", None, None, True, "reviewing"),
    ("2.0", "2.0", None, None, True, "up_to_date"),
    ("1.0", "2.0", {"kind": "pull_request"}, "1.5", False, "affected"),  # the open PR is updated by later releases
    ("1.0", "2.0", {"kind": "issue", "verdict": "blocked"}, "2.0", False, "blocked"),
    ("1.0", "2.0", {"kind": "issue", "verdict": "not_affected"}, "1.5", False, "update_available"),  # newer release since
    ("1.0", "2.0", {"kind": "issue"}, "2.0", False, "reported"),
    (None, "2.0", None, None, False, "unknown"),
])
def test_package_status_rules(pinned, latest, review, reviewed_to, reviewing, status):
    assert package_status(pinned, latest, review, reviewed_to, reviewing) == status


def test_registry_answers_are_cached(monkeypatch):
    calls = []
    monkeypatch.setattr(registry, "fetch_latest", lambda e, n: calls.append(n) or "1.2.3")
    monkeypatch.setattr(registry, "_cache", {})
    # Ticks: stored at 0; read at 1 (cached); read after expiry, then stored again.
    clock = iter([0.0, 1.0, registry.CACHE_SECONDS + 1, registry.CACHE_SECONDS + 1])
    now = lambda: next(clock)  # noqa: E731
    assert registry.latest_version("pypi", "x", now=now) == "1.2.3"
    assert registry.latest_version("pypi", "x", now=now) == "1.2.3"  # cached
    assert registry.latest_version("pypi", "x", now=now) == "1.2.3"  # expired: fetched again
    assert calls == ["x", "x"]


def test_registry_reads_pypi_and_npm_and_skips_prereleases():
    import httpx

    answers = {"/pypi/openai/json": {"info": {"version": "3.68.0"}}, "/pypi/beta/json": {"info": {"version": "2.0b1"}},
               "/express/latest": {"version": "5.1.0"}}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=answers[request.url.path])
                                    if request.url.path in answers else httpx.Response(404))
    with httpx.Client(transport=transport) as client:
        assert registry.fetch_latest("pypi", "openai", client=client) == "3.68.0"
        assert registry.fetch_latest("pypi", "beta", client=client) is None
        assert registry.fetch_latest("npm", "express", client=client) == "5.1.0"
        assert registry.fetch_latest("pypi", "missing", client=client) is None
        assert registry.fetch_latest("cargo", "serde", client=client) is None


def test_an_unmerged_pull_request_is_not_hidden_by_a_newer_review_that_misses_the_break():
    # What happened on the test repository: review A opened a PR for openai
    # 3.36.0 -> 3.68.0; review B of the same unchanged code said "not affected".
    pull = record("2026-12-14T05:45:00Z", "openai 3.36.0 → 3.68.0", "pull_request", verdict="affected",
                  upgrades=[{"integration": "openai", "from": "3.36.0", "to": "3.68.0"}])
    later = record("2026-12-14T07:55:00Z", "openai 3.36.0 → 3.68.0", verdict="not_affected",
                   upgrades=[{"integration": "openai", "from": "3.36.0", "to": "3.68.0"}])
    newest_first = [later, pull]
    assert governing_review(newest_first, "openai", "3.36.0") is pull
    # Merged: the pin reached the PR's target, so the newest review counts again.
    assert governing_review(newest_first, "openai", "3.68.0") is later
    # A PR for several packages doesn't say which one broke: newest review counts.
    multi = dict(pull, upgrades=[{"integration": "openai", "to": "3.68.0"}, {"integration": "pydantic", "to": "2.14.4"}])
    assert governing_review([later, multi], "openai", "3.36.0") is later


def test_a_review_that_posted_nothing_is_listed_without_a_link(files):
    _, reports, _ = files
    quiet = record("2026-12-12T10:00:00Z", "openai 3.36.0 → 3.68.0", verdict="not_affected", report="Fine.",
                   upgrades=[{"integration": "openai", "from": "3.36.0", "to": "3.68.0"}])
    quiet.update(kind="none", issue_url=None, opened=False)
    forged = dict(quiet, kind="issue", reported_at="2026-12-12T11:00:00Z")  # an issue must have a link
    path = reports.parent / "reports" / "someone__app.jsonl"
    path.write_text(path.read_text() + json.dumps(quiet) + "\n" + json.dumps(forged) + "\n")
    newest = page(files)["reviews"][0]
    assert newest["kind"] == "none" and newest["issue_url"] is None and newest["verdict"] == "not_affected"
    assert all(r["reported_at"] != "2026-12-12T11:00:00Z" for r in page(files)["reviews"])
