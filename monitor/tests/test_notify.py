"""Tests for notify: subscribers, what is sent when, and the dispatch request.

No test touches the network: ``httpx.MockTransport`` records each request
GitHub would receive. Payloads are checked against the same contract schema
as the envelope tests, so what a subscribed repository receives is always a
valid version-1 envelope.
"""

import dataclasses
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator

from bridgewatch_monitor.cli import main
from bridgewatch_monitor.github import GitHubClient
from bridgewatch_monitor.models import (
    ChangeEvent,
    DocumentRule,
    ManifestState,
    Source,
    Stream,
    StreamProgress,
)
from bridgewatch_monitor.notify import (
    EVENT_TYPE,
    ReplayError,
    SubscriberError,
    load_subscribers,
    pending_notifications,
    release_version,
    replay,
    run_notify,
)
from bridgewatch_monitor.store import Store

CONTRACTS = Path(__file__).resolve().parents[2] / "contracts"
VALIDATOR = Draft202012Validator(json.loads((CONTRACTS / "change_event.v1.schema.json").read_text(encoding="utf-8")))

REPO = "example-org/app"
OPENAI = Source(
    id="openai-python",
    integration="openai",
    source_kind="sdk_source",
    repository="openai/openai-python",
    streams=(Stream("releases", documents=(DocumentRule("", ("CHANGELOG.md",), "markdown"),)),),
)
# A watch-only stream: manifest never processes it, so its events need no wait.
STRIPE = Source(
    id="stripe-openapi",
    integration="stripe",
    source_kind="openapi_spec",
    repository="stripe/openapi",
    streams=(Stream("commits", path="openapi/spec3.json"),),
)
SOURCES = [OPENAI, STRIPE]


def openai_release(ref, detected_at="2026-11-26T19:13:05Z", origin="check"):
    return ChangeEvent(
        event_id=hashlib.sha256(f"openai-python:releases@{ref}".encode()).hexdigest(),
        source_id="openai-python",
        integration="openai",
        source_kind="sdk_source",
        repository="openai/openai-python",
        stream="releases",
        path=None,
        ref=ref,
        title=ref,
        occurred_at=detected_at,
        detected_at=detected_at,
        url=f"https://github.com/openai/openai-python/releases/tag/{ref}",
        prerelease=False,
        origin=origin,
    )


def stripe_commit(sha="a" * 40, detected_at="2026-11-27T10:00:00Z"):
    return ChangeEvent(
        event_id=hashlib.sha256(f"stripe-openapi:commits:openapi/spec3.json@{sha}".encode()).hexdigest(),
        source_id="stripe-openapi",
        integration="stripe",
        source_kind="openapi_spec",
        repository="stripe/openapi",
        stream="commits",
        path="openapi/spec3.json",
        ref=sha,
        title="Update OpenAPI for 2026-11-27",
        occurred_at=detected_at,
        detected_at=detected_at,
        url=f"https://github.com/stripe/openapi/commit/{sha}",
        prerelease=None,
        origin="check",
    )


def subscribers_file(tmp_path, *entries):
    path = tmp_path / "subscribers.json"
    path.write_text(json.dumps({"subscribers": list(entries)}), encoding="utf-8")
    return path


def subscriber(**overrides):
    return {"repository": REPO, "integrations": ["openai"], "since": "2026-11-26T00:00:00Z", **overrides}


def manifest_done_through(store, *events):
    """Record manifest progress on the openai stream up to the newest of ``events``."""
    newest = max(events, key=lambda event: (event.occurred_at, event.event_id))
    store.save_manifest_state(
        ManifestState(streams={"openai-python:releases": StreamProgress(newest.event_id, newest.occurred_at)},
                      documents={})
    )


@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "data")


class FakeGitHub:
    """Answers every dispatch with ``status`` and keeps the request bodies."""

    def __init__(self, status=204, headers=None):
        self.requests = []
        self.status, self.headers = status, headers or {}

    def handler(self, request):
        self.requests.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(self.status, headers=self.headers, json={} if self.status != 204 else None)

    def client(self):
        return GitHubClient("token", transport=httpx.MockTransport(self.handler))


# -- subscribers.json ------------------------------------------------------------


def test_valid_subscribers_load(tmp_path):
    (loaded,) = load_subscribers(SOURCES, subscribers_file(tmp_path, subscriber(notes="ours")))
    assert loaded.repository == REPO and loaded.integrations == ("openai",)
    assert loaded.since == "2026-11-26T00:00:00Z" and loaded.notes == "ours"


@pytest.mark.parametrize("entry, message", [
    (subscriber(integration=["openai"]), "unknown key"),
    (subscriber(repository="not-a-repo"), "owner/name"),
    (subscriber(integrations=[]), "non-empty list"),
    (subscriber(integrations=["opneai"]), "unknown integration"),
    (subscriber(since="2026-11-26"), "time like"),
])
def test_invalid_subscribers_are_rejected_with_their_position(tmp_path, entry, message):
    with pytest.raises(SubscriberError, match=message) as error:
        load_subscribers(SOURCES, subscribers_file(tmp_path, entry))
    assert "subscribers[0]" in str(error.value)


def test_duplicate_repository_and_bad_files_are_rejected(tmp_path):
    with pytest.raises(SubscriberError, match="listed twice"):
        load_subscribers(SOURCES, subscribers_file(tmp_path, subscriber(), subscriber()))
    # A missing file is not an error: no repository has subscribed yet.
    assert load_subscribers(SOURCES, tmp_path / "missing.json") == []
    (tmp_path / "broken.json").write_text("[]", encoding="utf-8")
    with pytest.raises(SubscriberError, match='"subscribers"'):
        load_subscribers(SOURCES, tmp_path / "broken.json")


def test_the_example_subscribers_file_is_valid():
    from bridgewatch_monitor.notify import EXAMPLE_SUBSCRIBERS_PATH
    from bridgewatch_monitor.registry import load_sources

    assert load_subscribers(load_sources(), EXAMPLE_SUBSCRIBERS_PATH)


def test_live_subscriptions_live_in_the_data_folder(tmp_path):
    # Runtime data, gitignored like notified.txt and the outbox, not source code.
    assert Store(tmp_path).subscribers_path == tmp_path / "subscribers.json"


# -- what is pending ---------------------------------------------------------------


def pending(tmp_path, store, *entries):
    subscribers = load_subscribers(SOURCES, subscribers_file(tmp_path, *(entries or [subscriber()])))
    notifications, waiting, _ = pending_notifications(SOURCES, subscribers, store)
    return notifications, waiting


def test_only_live_events_since_subscribing_for_subscribed_integrations(tmp_path, store):
    before = openai_release("v3.59.0", detected_at="2026-11-24T20:00:09Z")
    after = openai_release("v3.60.0")
    backfilled = openai_release("v3.58.0", detected_at="2026-11-27T00:00:00Z", origin="backfill")
    store.append_events([before, after, backfilled, stripe_commit()])
    manifest_done_through(store, before, after)

    notifications, waiting = pending(tmp_path, store)

    assert [(n.event.ref, n.repository) for n in notifications] == [("v3.60.0", REPO)]
    assert waiting == 0


def test_already_delivered_pairs_are_not_sent_again(tmp_path, store):
    event = openai_release("v3.60.0")
    store.append_events([event])
    manifest_done_through(store, event)
    store.append_notified(event.event_id, REPO)
    assert pending(tmp_path, store) == ([], 0)
    # Another subscriber still receives it.
    notifications, _ = pending(tmp_path, store, subscriber(), subscriber(repository="other/repo"))
    assert [n.repository for n in notifications] == ["other/repo"]


def test_events_wait_for_manifest_so_the_envelope_has_its_evidence(tmp_path, store):
    older, newer = openai_release("v3.59.0", "2026-11-26T01:00:00Z"), openai_release("v3.60.0")
    store.append_events([older, newer])

    assert pending(tmp_path, store) == ([], 2)  # manifest has not run yet

    manifest_done_through(store, older)
    notifications, waiting = pending(tmp_path, store)
    assert [n.event.ref for n in notifications] == ["v3.59.0"] and waiting == 1


def test_watch_only_streams_do_not_wait_for_manifest(tmp_path, store):
    store.append_events([stripe_commit()])
    notifications, waiting = pending(tmp_path, store, subscriber(integrations=["stripe"]))
    assert len(notifications) == 1 and waiting == 0


# -- sending -------------------------------------------------------------------------


def ready_store(tmp_path, store):
    event = openai_release("v3.60.0")
    store.append_events([event])
    manifest_done_through(store, event)
    return event, load_subscribers(SOURCES, subscribers_file(tmp_path, subscriber()))


def test_dispatch_carries_a_valid_envelope_and_is_recorded(tmp_path, store):
    event, subscribers = ready_store(tmp_path, store)
    github = FakeGitHub()

    summary = run_notify(SOURCES, subscribers, store, github.client())

    (request,) = github.requests
    method, path, body = request
    assert (method, path) == ("POST", f"/repos/{REPO}/dispatches")
    assert body["event_type"] == EVENT_TYPE
    assert body["client_payload"]["event"]["event_id"] == event.event_id
    assert list(VALIDATOR.iter_errors(body["client_payload"])) == []
    assert len(body["client_payload"]) <= 10  # GitHub's limit on top-level payload properties
    assert summary.sent == 1 and summary.failed == 0
    assert store.load_notified() == {(event.event_id, REPO)}

    # A second run has nothing left to send.
    assert run_notify(SOURCES, subscribers, store, github.client()).results == []
    assert len(github.requests) == 1


@pytest.mark.parametrize("status, hint", [(404, "no access"), (403, "cannot write"), (422, "rejected")])
def test_failed_dispatch_is_reported_and_left_pending(tmp_path, store, status, hint):
    _, subscribers = ready_store(tmp_path, store)
    summary = run_notify(SOURCES, subscribers, store, FakeGitHub(status).client())
    (result,) = summary.results
    assert summary.failed == 1 and hint in result.error
    assert store.load_notified() == set()


def test_rate_limit_stops_the_run_and_keeps_everything_pending(tmp_path, store):
    _, subscribers = ready_store(tmp_path, store)
    github = FakeGitHub(403, {"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1795000000"})
    summary = run_notify(SOURCES, subscribers, store, github.client())
    assert summary.rate_limited and summary.reset_at and summary.results == []
    assert store.load_notified() == set()


def test_network_error_is_not_retried(tmp_path, store):
    _, subscribers = ready_store(tmp_path, store)
    calls = []

    def unreachable(request):
        calls.append(request)
        raise httpx.ConnectError("no route")

    client = GitHubClient("token", transport=httpx.MockTransport(unreachable))
    summary = run_notify(SOURCES, subscribers, store, client)
    assert len(calls) == 1 and "network error" in summary.results[0].error


def test_dry_run_sends_and_records_nothing(tmp_path, store):
    _, subscribers = ready_store(tmp_path, store)
    summary = run_notify(SOURCES, subscribers, store, None, dry_run=True)
    assert summary.dry_run and summary.sent == 1
    assert store.load_notified() == set()


def test_ledger_survives_an_interrupted_append(store):
    store.append_notified("a" * 64, REPO)
    with store.notified_path.open("a", encoding="utf-8") as file:
        file.write("bbbb")  # a crash mid-line
    store.append_notified("c" * 64, REPO)
    assert store.load_notified() == {("a" * 64, REPO), ("c" * 64, REPO)}


# -- command -------------------------------------------------------------------------


@pytest.fixture
def cli_setup(tmp_path, store, monkeypatch):
    _, _ = ready_store(tmp_path, store)
    monkeypatch.setattr("bridgewatch_monitor.cli.load_sources", lambda: SOURCES)
    return ["notify", "--data-dir", str(store.data_dir), "--subscribers", str(tmp_path / "subscribers.json")]


def test_command_needs_the_dispatch_token_unless_dry_run(cli_setup, monkeypatch, capsys):
    monkeypatch.delenv("BRIDGEWATCH_DISPATCH_TOKEN", raising=False)
    assert main(cli_setup) == 2
    assert "BRIDGEWATCH_DISPATCH_TOKEN" in capsys.readouterr().err
    assert main([*cli_setup, "--dry-run"]) == 0
    assert "would send" in capsys.readouterr().out


def test_command_exits_1_when_a_dispatch_fails(cli_setup, monkeypatch, capsys):
    monkeypatch.setenv("BRIDGEWATCH_DISPATCH_TOKEN", "token")
    github = FakeGitHub(404)
    monkeypatch.setattr(
        "bridgewatch_monitor.cli.GitHubClient", lambda token: GitHubClient(token, transport=httpx.MockTransport(github.handler))
    )
    assert main(cli_setup) == 1
    assert "tried again on the next run" in capsys.readouterr().out


def test_command_reports_a_broken_subscribers_file(tmp_path, cli_setup, capsys):
    (tmp_path / "subscribers.json").write_text("{", encoding="utf-8")
    assert main(cli_setup) == 2
    assert "not valid JSON" in capsys.readouterr().err


# -- hosted delivery (outbox) ---------------------------------------------------------


def hosted_store(tmp_path, store):
    event = openai_release("v3.60.0")
    store.append_events([event])
    manifest_done_through(store, event)
    subscribers = load_subscribers(SOURCES, subscribers_file(tmp_path, subscriber(delivery="hosted")))
    return event, subscribers


def test_delivery_defaults_to_dispatch_and_rejects_unknown_values(tmp_path):
    (loaded,) = load_subscribers(SOURCES, subscribers_file(tmp_path, subscriber()))
    assert loaded.delivery == "dispatch"
    with pytest.raises(SubscriberError, match='"delivery" must be one of dispatch, hosted'):
        load_subscribers(SOURCES, subscribers_file(tmp_path, subscriber(delivery="email")))


def test_hosted_delivery_writes_a_valid_envelope_to_the_outbox_without_github(tmp_path, store):
    event, subscribers = hosted_store(tmp_path, store)

    summary = run_notify(SOURCES, subscribers, store, None)  # no GitHub client needed

    (path,) = store.outbox_dir.glob("*.json")
    assert path.name == f"{event.event_id}.example-org__app.json"
    message = json.loads(path.read_text(encoding="utf-8"))
    assert message["repository"] == REPO
    assert list(VALIDATOR.iter_errors(message["envelope"])) == []
    assert summary.sent == 1 and store.load_notified() == {(event.event_id, REPO)}
    # Recorded, so the next run queues nothing more.
    assert run_notify(SOURCES, subscribers, store, None).results == []


def test_hosted_dry_run_writes_nothing(tmp_path, store):
    _, subscribers = hosted_store(tmp_path, store)
    assert run_notify(SOURCES, subscribers, store, None, dry_run=True).sent == 1
    assert not store.outbox_dir.exists() and store.load_notified() == set()


def test_rewriting_an_outbox_message_replaces_it(tmp_path, store):
    event, _ = hosted_store(tmp_path, store)
    first = store.write_outbox(REPO, {"event": {"event_id": event.event_id}, "n": 1})
    second = store.write_outbox(REPO, {"event": {"event_id": event.event_id}, "n": 2})
    assert first == second and json.loads(second.read_text(encoding="utf-8"))["envelope"]["n"] == 2


def test_command_needs_no_token_when_every_subscriber_is_hosted(tmp_path, store, monkeypatch, capsys):
    hosted_store(tmp_path, store)
    monkeypatch.setattr("bridgewatch_monitor.cli.load_sources", lambda: SOURCES)
    monkeypatch.delenv("BRIDGEWATCH_DISPATCH_TOKEN", raising=False)
    args = ["notify", "--data-dir", str(store.data_dir), "--subscribers", str(tmp_path / "subscribers.json")]
    assert main(args) == 0
    assert "queued for hosted analysis" in capsys.readouterr().out
    assert len(list(store.outbox_dir.glob("*.json"))) == 1



# -- already up to date (pinned version) -------------------------------------------------


def test_a_repository_already_on_the_release_is_skipped(tmp_path, store):
    older, newer = openai_release("v3.59.0", "2026-11-26T01:00:00Z"), openai_release("v3.60.0")
    store.append_events([older, newer])
    manifest_done_through(store, older, newer)
    subscribers = load_subscribers(SOURCES, subscribers_file(
        tmp_path, subscriber(versions={"openai": "3.59.0"}), subscriber(repository="old/app", versions={"openai": "3.36.0"}),
        subscriber(repository="unpinned/app")))

    notifications, waiting, up_to_date = pending_notifications(SOURCES, subscribers, store)

    sent = sorted((n.event.ref, n.repository) for n in notifications)
    # example-org/app pins 3.59.0: it gets v3.60.0 only; the others get both.
    assert sent == [("v3.59.0", "old/app"), ("v3.59.0", "unpinned/app"),
                    ("v3.60.0", REPO), ("v3.60.0", "old/app"), ("v3.60.0", "unpinned/app")]
    assert up_to_date == 1 and waiting == 0
    assert run_notify(SOURCES, subscribers, store, None, dry_run=True).up_to_date == 1


def test_commits_and_non_version_tags_are_never_skipped(tmp_path, store):
    store.append_events([stripe_commit(), openai_release("nightly")])
    manifest_done_through(store, openai_release("nightly"))
    subscribers = load_subscribers(SOURCES, subscribers_file(
        tmp_path, subscriber(integrations=["openai", "stripe"], versions={"openai": "99.0.0"})))
    notifications, _, up_to_date = pending_notifications(SOURCES, subscribers, store)
    assert len(notifications) == 2 and up_to_date == 0


def test_versions_must_name_subscribed_integrations(tmp_path):
    with pytest.raises(SubscriberError, match="not subscribed to: stripe"):
        load_subscribers(SOURCES, subscribers_file(tmp_path, subscriber(versions={"stripe": "1.0.0"})))
    with pytest.raises(SubscriberError, match="version strings"):
        load_subscribers(SOURCES, subscribers_file(tmp_path, subscriber(versions={"openai": 3})))


# -- evidence-only sources, pre-releases, monorepo tags ------------------------------


def test_evidence_only_sources_never_notify(tmp_path, store):
    """API specs are ingested for the agent, but their commits trigger nothing."""
    silent = [OPENAI, dataclasses.replace(STRIPE, notify=False)]
    store.append_events([stripe_commit()])
    subscribers = load_subscribers(silent, subscribers_file(tmp_path, subscriber(integrations=["stripe"])))
    assert pending_notifications(silent, subscribers, store) == ([], 0, 0)


def test_pre_releases_are_never_notified(tmp_path, store):
    alpha = dataclasses.replace(openai_release("v3.61.0a1"), prerelease=True)
    store.append_events([alpha])
    manifest_done_through(store, alpha)
    assert pending(tmp_path, store) == ([], 0)


@pytest.mark.parametrize(
    ("tag", "version"),
    [("v3.60.0", "3.60.0"), ("sdk-v1.20.0", "1.20.0"), ("3.1.3", "3.1.3"), ("latest", "latest")],
)
def test_release_version_drops_any_tag_prefix(tag, version):
    assert release_version(tag) == version


def test_a_monorepo_tag_is_compared_by_its_version(tmp_path, store):
    event = openai_release("sdk-v1.20.0")
    store.append_events([event])
    manifest_done_through(store, event)
    notifications, _ = pending(tmp_path, store, subscriber(versions={"openai": "1.20.0"}))
    assert notifications == []  # already on 1.20.0


# -- replay (demos) -------------------------------------------------------------------------


def replay_setup(tmp_path, store):
    """A delivered, ingested release and a hosted subscriber that joined after it."""
    event, _ = hosted_store(tmp_path, store)
    entry = subscriber(delivery="hosted", since="2026-12-01T00:00:00Z")
    store.subscribers_path.write_text(json.dumps({"subscribers": [entry]}), encoding="utf-8")
    store.append_notified(event.event_id, REPO)
    return event, load_subscribers(SOURCES, store.subscribers_path)


def test_replay_requeues_a_release_despite_since_and_earlier_delivery(tmp_path, store):
    event, subscribers = replay_setup(tmp_path, store)
    assert pending_notifications(SOURCES, subscribers, store)[0] == []  # notify would skip it

    replayed = replay(subscribers, store, REPO, event_id=event.event_id[:10])

    assert replayed == event
    (path,) = store.outbox_dir.glob("*.json")
    assert list(VALIDATOR.iter_errors(json.loads(path.read_text(encoding="utf-8"))["envelope"])) == []


def test_replay_by_source_picks_the_newest_live_full_release(tmp_path, store):
    _, subscribers = replay_setup(tmp_path, store)
    newer = openai_release("v3.61.0", "2026-11-28T00:00:00Z")
    alpha = dataclasses.replace(openai_release("v3.62.0a1", "2026-11-29T00:00:00Z"), prerelease=True)
    old_history = openai_release("v3.70.0", "2026-11-30T00:00:00Z", origin="backfill")
    store.append_events([newer, alpha, old_history])
    manifest_done_through(store, newer, alpha)
    assert replay(subscribers, store, REPO, source_id="openai-python") == newer


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"repository": "someone/else", "event_id": "0"}, "not a hosted subscriber"),
        ({"repository": REPO}, "exactly one"),
        ({"repository": REPO, "event_id": "zzz"}, "0 events match"),
        ({"repository": REPO, "source_id": "stripe-openapi"}, "no live releases"),
    ],
)
def test_replay_errors_name_the_problem(tmp_path, store, kwargs, message):
    _, subscribers = replay_setup(tmp_path, store)
    with pytest.raises(ReplayError, match=message):
        replay(subscribers, store, **kwargs)


def test_replay_command(tmp_path, store, monkeypatch, capsys):
    event, _ = replay_setup(tmp_path, store)
    monkeypatch.setattr("bridgewatch_monitor.cli.load_sources", lambda: SOURCES)
    args = ["replay", "--repository", REPO, "--source", "openai-python", "--data-dir", str(store.data_dir)]
    assert main(args) == 0
    assert f"Queued openai-python v3.60.0 ({event.event_id[:12]})" in capsys.readouterr().out
    assert main(["replay", "--repository", "x/y", "--event", "0", "--data-dir", str(store.data_dir)]) == 2
