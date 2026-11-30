"""Tests for the read-only subscriptions endpoint (GET /subscriptions)."""

import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from bridgewatch_rag.main import app
from bridgewatch_rag.subscriptions import REPORTS_PER_REPOSITORY, read_subscriptions

ENTRY = {"repository": "someone/app", "integrations": ["openai"], "since": "2026-11-26T00:00:00Z",
         "delivery": "hosted", "notes": "Subscribed by subscribe"}


def report(n, repository="someone/app", url=None):
    return {"repository": repository, "event_id": f"e{n}", "change": f"openai release v3.{n}.0",
            "issue_url": url or f"https://github.com/{repository}/issues/{n}", "opened": True,
            "reported_at": f"2026-11-{n:02d}T10:00:00Z"}


@pytest.fixture
def files(tmp_path):
    subscribers = tmp_path / "subscribers.json"
    subscribers.write_text(json.dumps({"subscribers": [ENTRY, {"repository": "other/repo", "integrations": ["stripe"]}]}))
    return subscribers, tmp_path / "reports.jsonl"


def test_missing_subscriber_list_is_an_empty_state(tmp_path):
    assert read_subscriptions(tmp_path / "none.json", tmp_path / "none.jsonl") == {"configured": False,
                                                                                  "subscriptions": []}


def test_subscriptions_carry_their_latest_reports_newest_first(files):
    subscribers, reports = files
    lines = [report(n) for n in range(1, REPORTS_PER_REPOSITORY + 3)] + [report(9, "other/repo")]
    reports.write_text("\n".join(json.dumps(line) for line in lines) + "\n{interrupted")

    result = read_subscriptions(subscribers, reports)

    first, second = result["subscriptions"]
    assert first["repository"] == "someone/app" and first["url"] == "https://github.com/someone/app"
    assert first["delivery"] == "hosted" and first["integrations"] == ["openai"]
    assert [r["event_id"] for r in first["reports"]] == ["e7", "e6", "e5", "e4", "e3"]
    assert second["delivery"] == "dispatch" and [r["event_id"] for r in second["reports"]] == ["e9"]


def test_reports_must_link_to_github(files):
    subscribers, reports = files
    reports.write_text(json.dumps(report(1, url="javascript:alert(1)")) + "\n")
    assert read_subscriptions(subscribers, reports)["subscriptions"][0]["reports"] == []


def test_a_broken_subscriber_list_is_unavailable_not_empty(tmp_path):
    broken = tmp_path / "subscribers.json"
    broken.write_text("{")
    with pytest.raises(HTTPException) as error:
        read_subscriptions(broken, tmp_path / "reports.jsonl")
    assert error.value.status_code == 503


def test_endpoint_serves_the_configured_files(files, monkeypatch):
    client = TestClient(app)
    subscribers, reports = files
    reports.write_text(json.dumps(report(3)) + "\n")
    monkeypatch.setattr("bridgewatch_rag.config.SUBSCRIBERS_PATH", subscribers)
    monkeypatch.setattr("bridgewatch_rag.config.SUBSCRIPTION_REPORTS_PATH", reports)
    response = client.get("/subscriptions")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert response.json()["subscriptions"][0]["reports"][0]["change"] == "openai release v3.3.0"
