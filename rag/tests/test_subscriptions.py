"""Tests for the read-only subscriptions endpoint (GET /subscriptions)."""

import json
import os
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from bridgewatch_rag.main import app
from bridgewatch_rag.subscriptions import (
    REPORTS_PER_REPOSITORY,
    install_url,
    read_subscriptions,
    supported_packages,
)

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


def test_missing_subscriber_list_is_an_empty_state(tmp_path, monkeypatch):
    monkeypatch.setattr("bridgewatch_rag.config.APP_SLUG", "")
    assert read_subscriptions(tmp_path / "none.json", tmp_path / "none.jsonl", tmp_path / "none-sources.json") == {
        "configured": False, "install_url": None, "supported": [], "subscriptions": []}


def test_subscriptions_carry_their_latest_reports_newest_first(files):
    subscribers, reports = files
    lines = [report(n) for n in range(1, REPORTS_PER_REPOSITORY + 3)] + [report(9, "other/repo")]
    reports.write_text("\n".join(json.dumps(line) for line in lines) + "\n{interrupted")

    result = read_subscriptions(subscribers, reports)

    first, second = result["subscriptions"]
    assert first["repository"] == "someone/app" and first["url"] == "https://github.com/someone/app"
    assert first["integrations"] == ["openai"]
    assert "delivery" not in first  # routing stays in subscribers.json; the page doesn't show it
    assert [r["event_id"] for r in first["reports"]] == ["e7", "e6", "e5", "e4", "e3"]
    assert [r["event_id"] for r in second["reports"]] == ["e9"]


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


def test_a_change_reported_more_than_once_shows_only_its_newest_report(files):
    subscribers, reports = files
    first, retried, other = report(3), report(3), report(4)
    retried["reported_at"], retried["issue_url"] = "2026-11-30T21:00:00Z", "https://github.com/someone/app/issues/9"
    # Written out of order: the newest wins by time, not by position in the file.
    reports.write_text("\n".join(json.dumps(line) for line in (retried, other, first)) + "\n")

    shown = read_subscriptions(subscribers, reports)["subscriptions"][0]["reports"]

    assert [(r["event_id"], r["issue_url"]) for r in shown] == [
        ("e3", "https://github.com/someone/app/issues/9"), ("e4", "https://github.com/someone/app/issues/4")]


def test_each_subscription_carries_its_pins(tmp_path):
    subscribers = tmp_path / "subscribers.json"
    subscribers.write_text(json.dumps({"subscribers": [
        {**ENTRY, "repository": "me/app", "installation_id": 191884995, "versions": {"openai": "3.36.0"}},
        ENTRY,
        {**ENTRY, "repository": "me/odd", "versions": ["not", "a", "map"]},
    ]}))

    via_app, by_hand, odd = read_subscriptions(subscribers, tmp_path / "reports.jsonl")["subscriptions"]

    assert via_app["versions"] == {"openai": "3.36.0"}
    assert by_hand["versions"] == {}
    assert odd["versions"] == {}  # a malformed value is shown as "no pins", not an error
    assert "installation_id" not in via_app  # internal to the monitor and worker


@pytest.mark.parametrize(("slug", "expected"), [
    ("bridgewatch-ac-215", "https://github.com/apps/bridgewatch-ac-215/installations/new"),
    ("", None),
    ("Evil/../x", None),
    ('x"><script>', None),
])
def test_install_url_comes_from_a_valid_slug(slug, expected):
    assert install_url(slug) == expected


def test_endpoint_includes_the_install_link(files, monkeypatch):
    subscribers, reports = files
    monkeypatch.setattr("bridgewatch_rag.config.SUBSCRIBERS_PATH", subscribers)
    monkeypatch.setattr("bridgewatch_rag.config.SUBSCRIPTION_REPORTS_PATH", reports)
    monkeypatch.setattr("bridgewatch_rag.config.APP_SLUG", "bridgewatch-ac-215")

    body = TestClient(app).get("/subscriptions").json()

    assert body["install_url"] == "https://github.com/apps/bridgewatch-ac-215/installations/new"


# -- supported packages ---------------------------------------------------------------


def test_supported_packages_skip_evidence_only_sources_and_are_sorted(tmp_path):
    sources = tmp_path / "sources.json"
    sources.write_text(json.dumps({"sources": [
        {"id": "stripe-openapi", "integration": "stripe", "repository": "stripe/openapi", "notify": False},
        {"id": "openai-node", "integration": "openai-node", "repository": "openai/openai-node",
         "packages": [{"ecosystem": "npm", "name": "openai"}]},
        {"id": "openai-python", "integration": "openai", "repository": "openai/openai-python",
         "packages": [{"ecosystem": "pypi", "name": "openai"}]},
        {"id": "anthropic-python", "integration": "anthropic", "repository": "anthropics/anthropic-sdk-python",
         "packages": [{"ecosystem": "pypi", "name": "anthropic"}]},
    ]}))
    assert [(p["ecosystem"], p["name"], p["integration"]) for p in supported_packages(sources)] == [
        ("npm", "openai", "openai-node"), ("pypi", "anthropic", "anthropic"), ("pypi", "openai", "openai")]


def test_a_missing_or_broken_sources_file_hides_the_list(tmp_path):
    assert supported_packages(tmp_path / "missing.json") == []
    broken = tmp_path / "sources.json"
    broken.write_text("{not json")
    assert supported_packages(broken) == []


def test_the_real_monitor_registry_lists_twenty_packages():
    real = Path(__file__).resolve().parents[2] / "monitor" / "sources.json"
    packages = supported_packages(real)
    assert len(packages) == 20
    assert {"pypi", "npm"} == {p["ecosystem"] for p in packages}


def test_review_state_follows_the_onboarding_message(tmp_path):
    from bridgewatch_rag.subscriptions import review_state

    outbox = tmp_path / "outbox"
    (outbox / "done").mkdir(parents=True)
    name = "onboarding.acme__app.json"
    assert review_state(outbox, "acme/app") == {"state": "ready"}

    (outbox / name).write_text("{}")
    assert review_state(outbox, "acme/app") == {"state": "reviewing"}

    (outbox / name).rename(outbox / "done" / name)  # the worker finished it
    os.utime(outbox / "done" / name, (1_000_000, 1_000_000))
    assert review_state(outbox, "acme/app", now=1_000_600) == {
        "state": "cooldown", "available_at": "1970-01-12T14:16:40Z"}
    assert review_state(outbox, "acme/app", now=1_002_000) == {"state": "ready"}


def test_a_queued_added_package_review_shows_as_reviewing_without_a_cooldown(tmp_path):
    from bridgewatch_rag.subscriptions import review_state

    outbox = tmp_path / "outbox"
    (outbox / "done").mkdir(parents=True)
    (outbox / "onboarding.acme__app+stripe.json").write_text("{}")
    assert review_state(outbox, "acme/app") == {"state": "reviewing"}
    assert review_state(outbox, "acme/ap") == {"state": "ready"}  # another repository's prefix

    (outbox / "onboarding.acme__app+stripe.json").rename(outbox / "done" / "onboarding.acme__app+stripe.json")
    assert review_state(outbox, "acme/app") == {"state": "ready"}  # Review now stays available


def test_subscriptions_say_which_repositories_the_app_covers(tmp_path):
    subscribers = tmp_path / "subscribers.json"
    subscribers.write_text(json.dumps({"subscribers": [
        {"repository": "acme/app", "integrations": ["openai"], "installation_id": 7},
        {"repository": "me/by-hand", "integrations": ["openai"]},
    ]}))
    result = read_subscriptions(subscribers, tmp_path / "outbox" / "reports.jsonl", tmp_path / "none.json")
    assert [(s["app_connected"], s["review"]) for s in result["subscriptions"]] == [
        (True, {"state": "ready"}), (False, {"state": "ready"})]

