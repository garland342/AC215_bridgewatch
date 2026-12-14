"""Tests for the GitHub App's webhook server and the installation sync.

``World`` plays all of GitHub at once: the App endpoints (installations,
tokens) and the repositories' contents, which tests edit between events to
simulate pushes. The App itself is the real ``GitHubApp`` with a throwaway
key, so these tests also prove that every repository read uses a token
minted for that one repository.
"""

import dataclasses
import hashlib
import hmac
import json
import threading
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from bridgewatch_monitor import cli, installations
from bridgewatch_monitor.github_app import GitHubApp
from bridgewatch_monitor.installations import sync_installations
from bridgewatch_monitor.models import Package, Source, Stream
from bridgewatch_monitor.notify import SubscriberError, load_subscribers
from bridgewatch_monitor.subscribe import Dependency, Discovery, subscribe
from bridgewatch_monitor.webhook import Context, create_app, route, verify_signature

OPENAI = Source(
    id="openai-python", integration="openai", source_kind="sdk_source", repository="openai/openai-python",
    streams=(Stream("releases"),), packages=(Package("pypi", "openai"),),
)
SOURCES = [OPENAI]
SECRET = "test-webhook-secret"


@pytest.fixture(scope="module")
def private_key():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()
    ).decode()


class World:
    """A fake GitHub: installations, the repositories they cover, and those repositories' files."""

    def __init__(self):
        self.files = {}  # "owner/name" -> {path: text}
        self.installations = {}  # id -> {"account": ..., "repositories": [...], "suspended": bool}
        self.repository_reads = []  # (repository, Authorization header) for every contents read
        self.fail_listing = set()  # installation ids whose repositories can't be listed
        self.comments = []  # (repository, issue number, body) the App posted

    def add(self, installation_id, repository, files, account=None, suspended=False):
        self.files[repository] = files
        entry = self.installations.setdefault(
            installation_id,
            {"account": account or repository.split("/")[0], "repositories": [], "suspended": suspended},
        )
        entry["repositories"].append(repository)

    def __call__(self, request):
        path, auth = request.url.path, request.headers.get("Authorization", "")
        if request.method == "POST" and path.endswith("/access_tokens"):
            installation_id = int(path.split("/")[3])
            body = json.loads(request.content)
            scope = body.get("repositories", ["*all*"])[0]
            expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
            return httpx.Response(201, json={"token": f"ghs_{installation_id}_{scope}", "expires_at": expires})
        if request.method == "POST" and path.endswith("/comments"):
            repository = path.removeprefix("/repos/").split("/issues/")[0]
            self.comments.append((repository, int(path.split("/")[-2]), json.loads(request.content)["body"]))
            return httpx.Response(201, json={})
        if path == "/app/installations":
            return httpx.Response(200, json=[
                {"id": i, "account": {"login": e["account"]}, "repository_selection": "selected",
                 "suspended_at": "2026-12-01T00:00:00Z" if e["suspended"] else None}
                for i, e in self.installations.items()
            ])
        if path == "/installation/repositories":
            installation_id = int(auth.removeprefix("Bearer ghs_").split("_")[0])
            if installation_id in self.fail_listing:
                return httpx.Response(500)
            names = self.installations[installation_id]["repositories"]
            return httpx.Response(200, json={"repositories": [{"full_name": n} for n in names]})
        for repository, files in self.files.items():
            if path == f"/repos/{repository}":
                return httpx.Response(200, json={"default_branch": "main"})
            if path == f"/repos/{repository}/git/trees/main":
                tree = [{"path": name, "type": "blob"} for name in files]
                return httpx.Response(200, json={"sha": "c" * 40, "tree": tree, "truncated": False})
            prefix = f"/repos/{repository}/contents/"
            if path.startswith(prefix):
                self.repository_reads.append((repository, auth))
                return httpx.Response(200, content=files[path.removeprefix(prefix)].encode())
        return httpx.Response(404, json={"message": "Not Found"})


@pytest.fixture
def world():
    return World()


@pytest.fixture
def context(world, private_key, tmp_path):
    app = GitHubApp("12345", private_key, transport=httpx.MockTransport(world), sleep=lambda _: None)
    return Context(app=app, sources=SOURCES, subscribers=tmp_path / "subscribers.json")


def entries(context):
    path = context.subscribers
    return {e["repository"]: e for e in json.loads(path.read_text())["subscribers"]} if path.exists() else {}


def install_payload(installation_id, *repositories, action="created"):
    return {"action": action, "installation": {"id": installation_id},
            "repositories": [{"full_name": r} for r in repositories]}


def push_payload(repository, installation_id=7, ref="refs/heads/main", **changes):
    commit = {"added": changes.get("added", []), "modified": changes.get("modified", []),
              "removed": changes.get("removed", [])}
    return {"ref": ref, "deleted": False, "installation": {"id": installation_id}, "commits": [commit],
            "repository": {"full_name": repository, "default_branch": "main"}}


# -- installs and uninstalls ---------------------------------------------------


def test_install_subscribes_repositories_that_use_a_monitored_package(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai==3.36.0\n"})
    world.add(7, "me/site", {"requirements.txt": "flask\n"})

    lines = route("installation", install_payload(7, "me/app", "me/site"), context)

    assert lines == ["me/app: subscribed to openai (versions openai 3.36.0)",
                     "me/site: no monitored package (1 packages in 1 dependency files); not subscribed"]
    entry = entries(context)["me/app"]
    assert entry["installation_id"] == 7 and entry["delivery"] == "hosted"
    assert "the Bridgewatch GitHub App" in entry["notes"]
    (subscriber,) = load_subscribers(SOURCES, context.subscribers)  # notify accepts the file
    assert subscriber.installation_id == 7


def test_each_repository_is_read_with_its_own_token(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai\n"})

    route("installation", install_payload(7, "me/app"), context)

    assert world.repository_reads == [("me/app", "Bearer ghs_7_app")]


def test_repositories_added_and_removed(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai\n"})
    route("installation_repositories",
          {"action": "added", "installation": {"id": 7}, "repositories_added": [{"full_name": "me/app"}]}, context)
    assert "me/app" in entries(context)

    lines = route("installation_repositories",
                  {"action": "removed", "installation": {"id": 7}, "repositories_removed": [{"full_name": "me/app"}]},
                  context)

    assert lines == ["me/app: unsubscribed"] and entries(context) == {}


def test_uninstall_removes_only_that_installations_repositories(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai\n"})
    world.add(8, "team/app", {"requirements.txt": "openai\n"})
    route("installation", install_payload(7, "me/app"), context)
    route("installation", install_payload(8, "team/app"), context)

    lines = route("installation", {"action": "deleted", "installation": {"id": 7}}, context)

    assert lines == ["me/app: unsubscribed (App uninstalled)"]
    assert list(entries(context)) == ["team/app"]


def test_unsuspend_lists_the_repositories_itself(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai\n"})

    route("installation", {"action": "unsuspend", "installation": {"id": 7}}, context)

    assert "me/app" in entries(context)


# -- pushes --------------------------------------------------------------------


def test_push_to_another_branch_or_without_dependency_changes_does_nothing(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai\n"})

    assert route("push", push_payload("me/app", ref="refs/heads/feature", modified=["requirements.txt"]),
                 context) == ["me/app: push to refs/heads/feature; not the default branch"]
    assert route("push", push_payload("me/app", modified=["README.md"]), context) == [
        "me/app: push changed no dependency file"]
    assert world.repository_reads == [] and entries(context) == {}


def test_push_that_upgrades_the_pin_updates_the_subscription(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai==3.36.0\n"})
    route("installation", install_payload(7, "me/app"), context)
    since = entries(context)["me/app"]["since"]

    world.files["me/app"]["requirements.txt"] = "openai==3.70.0\n"
    lines = route("push", push_payload("me/app", modified=["requirements.txt"]), context)

    assert lines == ["me/app: push changed requirements.txt", "me/app: subscribed to openai (versions openai 3.70.0)"]
    assert entries(context)["me/app"]["versions"] == {"openai": "3.70.0"}
    assert entries(context)["me/app"]["since"] == since  # no replay of older releases


def test_push_that_removes_the_package_unsubscribes(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai\n"})
    route("installation", install_payload(7, "me/app"), context)

    world.files["me/app"]["requirements.txt"] = "flask\n"
    lines = route("push", push_payload("me/app", modified=["requirements.txt"]), context)

    assert lines[-1].endswith("no monitored package any more (1 packages in 1 dependency files); unsubscribed")
    assert entries(context) == {}


def test_push_that_adds_the_package_subscribes_a_skipped_repository(world, context):
    world.add(7, "me/site", {"requirements.txt": "flask\n"})
    route("installation", install_payload(7, "me/site"), context)
    assert entries(context) == {}

    world.files["me/site"]["requirements.txt"] = "flask\nopenai\n"
    route("push", push_payload("me/site", modified=["requirements.txt"]), context)

    assert "me/site" in entries(context)


# -- repository changes --------------------------------------------------------


def test_rename_and_transfer_move_the_subscription(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai\n"})
    route("installation", install_payload(7, "me/app"), context)

    route("repository", {"action": "renamed", "installation": {"id": 7},
                         "repository": {"full_name": "me/app2"},
                         "changes": {"repository": {"name": {"from": "app"}}}}, context)
    assert list(entries(context)) == ["me/app2"]

    lines = route("repository", {"action": "transferred", "installation": {"id": 7},
                                 "repository": {"full_name": "team/app2"},
                                 "changes": {"owner": {"from": {"user": {"login": "me"}}}}}, context)
    assert lines == ["me/app2: now team/app2; subscription moved"]
    assert entries(context)["team/app2"]["installation_id"] == 7


def test_archive_unsubscribes(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai\n"})
    route("installation", install_payload(7, "me/app"), context)

    lines = route("repository", {"action": "archived", "installation": {"id": 7},
                                 "repository": {"full_name": "me/app"}}, context)

    assert lines == ["me/app: archived; unsubscribed"] and entries(context) == {}


def test_other_events_do_nothing(context):
    assert route("ping", {"zen": "Keep it logically awesome."}, context) == ["ping: nothing to do"]
    assert route("installation", {"action": "suspend", "installation": {"id": 7}}, context) == [
        "installation.suspend: nothing to do"]


# -- the HTTP server -----------------------------------------------------------


def signed(body, secret=SECRET):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def post(client, payload, *, event="push", delivery="d-1", signature=None, body=None):
    body = body if body is not None else json.dumps(payload).encode()
    headers = {"X-GitHub-Event": event, "X-GitHub-Delivery": delivery,
               "X-Hub-Signature-256": signature if signature is not None else signed(body)}
    return client.post("/webhook", content=body, headers=headers)


@pytest.fixture
def server():
    handled = []

    def handle(event, payload):
        handled.append((event, payload))
        return ["done"]

    return TestClient(create_app(SECRET, handle)), handled


def test_signature_check():
    body = b'{"a": 1}'
    assert verify_signature(SECRET, body, signed(body))
    assert not verify_signature(SECRET, body, signed(body, "other-secret"))
    assert not verify_signature(SECRET, b'{"a": 2}', signed(body))  # tampered body
    assert not verify_signature(SECRET, body, None)
    assert not verify_signature(SECRET, body, "sha1=" + "0" * 40)


def test_a_signed_delivery_is_accepted_then_handled(server):
    client, handled = server

    response = post(client, {"action": "created"}, event="installation")

    assert response.status_code == 202
    assert handled == [("installation", {"action": "created"})]  # TestClient runs background tasks


@pytest.mark.parametrize("signature", ["", "sha256=" + "0" * 64, signed(b"something else")])
def test_unsigned_or_forged_deliveries_are_refused_and_not_handled(server, signature):
    client, handled = server

    assert post(client, {"action": "created"}, signature=signature).status_code == 401
    assert handled == []


def test_a_repeated_delivery_is_handled_once(server):
    client, handled = server

    assert post(client, {}, delivery="same").status_code == 202
    assert post(client, {}, delivery="same").json() == {"status": "duplicate"}
    assert len(handled) == 1


def test_a_failed_delivery_can_be_redelivered():
    calls = []

    def handle(event, payload):
        calls.append(event)
        if len(calls) == 1:
            raise RuntimeError("GitHub was down")
        return ["done"]

    client = TestClient(create_app(SECRET, handle))
    post(client, {}, delivery="retry-me")
    post(client, {}, delivery="retry-me")

    assert calls == ["push", "push"]


def test_bad_requests(server):
    client, handled = server
    body = b"not json"
    assert post(client, None, body=body).status_code == 400
    headers = {"X-Hub-Signature-256": signed(b"{}")}
    assert client.post("/webhook", content=b"{}", headers=headers).status_code == 400  # no event name
    assert handled == []


def test_health_check(server):
    assert server[0].get("/healthz").json() == {"status": "ok"}


def test_an_empty_secret_is_refused():
    with pytest.raises(ValueError, match="BRIDGEWATCH_APP_WEBHOOK_SECRET"):
        create_app("", lambda event, payload: [])


def test_end_to_end_install_through_http(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai\n"})
    client = TestClient(create_app(SECRET, lambda event, payload: route(event, payload, context)))

    assert post(client, install_payload(7, "me/app"), event="installation").status_code == 202

    assert entries(context)["me/app"]["installation_id"] == 7


# -- app-sync ------------------------------------------------------------------


def manual_entry(repository, since="2026-11-26T00:00:00Z"):
    return {"repository": repository, "integrations": ["openai"], "since": since, "delivery": "hosted"}


def test_sync_repairs_the_file(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai==3.36.0\n"})  # covered, subscribed by hand before
    world.add(7, "me/new", {"requirements.txt": "openai\n"})  # installed while the server was down
    context.subscribers.write_text(json.dumps({"subscribers": [
        manual_entry("me/app"),
        manual_entry("garland/team-repo"),  # by hand, App not installed there
        {**manual_entry("me/gone"), "installation_id": 7},  # removed from the App while down
    ]}))

    summary = sync_installations(context.app, SOURCES, context.subscribers)

    result = entries(context)
    assert sorted(result) == ["garland/team-repo", "me/app", "me/new"]
    assert result["me/app"]["installation_id"] == 7
    assert result["me/app"]["since"] == "2026-11-26T00:00:00Z"  # converted, history kept
    assert "installation_id" not in result["garland/team-repo"]
    assert summary.manual == ["garland/team-repo"]
    assert "me/gone: unsubscribed" in summary.changes and summary.errors == []


def test_sync_never_removes_entries_it_could_not_check(world, context):
    world.add(7, "me/app", {"requirements.txt": "openai\n"})
    world.add(8, "paused/app", {"requirements.txt": "openai\n"}, suspended=True)
    context.subscribers.write_text(json.dumps({"subscribers": [
        {**manual_entry("me/app"), "installation_id": 7},
        {**manual_entry("paused/app"), "installation_id": 8},
    ]}))
    world.fail_listing.add(7)  # GitHub fails while listing installation 7

    summary = sync_installations(context.app, SOURCES, context.subscribers)

    assert sorted(entries(context)) == ["me/app", "paused/app"]
    assert len(summary.errors) == 1 and summary.errors[0].startswith("installation 7 (me)")


# -- subscribers.json details ---------------------------------------------------


def discovery_for(repository):
    dependency = Dependency("pypi", "openai", "requirements.txt", "3.36.0")
    return Discovery(repository, "main", "c" * 40, ["requirements.txt"], [dependency], {"openai": [dependency]})


def test_concurrent_writers_never_lose_each_others_changes(tmp_path):
    path = tmp_path / "subscribers.json"
    threads = [threading.Thread(target=subscribe, args=(discovery_for(f"me/app{n}"), SOURCES),
                                kwargs={"delivery": "hosted", "path": path}) for n in range(20)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(load_subscribers(SOURCES, path)) == 20


def test_resubscribing_by_hand_keeps_the_installation(tmp_path):
    path = tmp_path / "subscribers.json"
    subscribe(discovery_for("me/app"), SOURCES, delivery="hosted", path=path, installation_id=7)

    entry = subscribe(discovery_for("me/app"), SOURCES, delivery="hosted", path=path)

    assert entry["installation_id"] == 7


@pytest.mark.parametrize("value", [True, 0, -1, "7", 1.5])
def test_notify_rejects_a_malformed_installation_id(tmp_path, value):
    path = tmp_path / "subscribers.json"
    path.write_text(json.dumps({"subscribers": [{**manual_entry("me/app"), "installation_id": value}]}))

    with pytest.raises(SubscriberError, match="installation_id"):
        load_subscribers(SOURCES, path)


# -- commands --------------------------------------------------------------------


def test_webhook_command_needs_the_secret(monkeypatch, capsys):
    monkeypatch.delenv("BRIDGEWATCH_APP_WEBHOOK_SECRET", raising=False)

    assert cli.main(["webhook"]) == cli.EXIT_CONFIG
    assert "BRIDGEWATCH_APP_WEBHOOK_SECRET" in capsys.readouterr().err


def test_app_sync_command(world, context, monkeypatch, capsys):
    world.add(7, "me/app", {"requirements.txt": "openai\n"})
    monkeypatch.setattr(cli, "load_sources", lambda: SOURCES)
    monkeypatch.setattr(cli.GitHubApp, "from_env", classmethod(lambda cls: context.app))

    assert cli.main(["app-sync", "--subscribers", str(context.subscribers)]) == cli.EXIT_OK

    out = capsys.readouterr().out
    assert "me/app: subscribed to openai" in out and "1 repository change, 0 errors" in out



AXIOS = Source(
    id="axios", integration="axios", source_kind="sdk_source", repository="axios/axios",
    streams=(Stream("releases", tag_prefix="v"),), packages=(Package("npm", "axios"),),
)


# -- onboarding on connect ----------------------------------------------------------


@pytest.fixture
def latest(monkeypatch):
    newest = {"openai": "3.68.0", "axios": "1.9.0"}
    monkeypatch.setattr(installations, "latest_version", lambda ecosystem, name: newest.get(name))
    return newest


def onboarding_file(context, repository):
    return context.subscribers.parent / "outbox" / f"onboarding.{repository.replace('/', '__')}.json"


def test_a_new_repository_gets_one_onboarding_message_for_packages_it_is_behind_on(world, context, latest, monkeypatch):
    started = []
    monkeypatch.setattr(installations.onboarding_job, "launch_onboarding", lambda r: started.append(r) or "job-1")
    context = dataclasses.replace(context, sources=[OPENAI, AXIOS])
    world.add(7, "acme/app", {"requirements.txt": "openai==3.58.0\n",
                              "web/package.json": json.dumps({"dependencies": {"axios": "^1.0.0"}})})
    route("installation", install_payload(7, "acme/app"), context)

    assert started == ["acme/app"]  # the review starts right away in the cluster
    message = json.loads(onboarding_file(context, "acme/app").read_text())
    assert message["repository"] == "acme/app"
    # axios has no exact version: it is assumed to be the latest, so not behind.
    assert message["onboarding"]["packages"] == [{
        "integration": "openai", "ecosystem": "pypi", "package": "openai", "version": "3.58.0",
        "latest": "3.68.0", "upstream": "openai/openai-python", "tag_prefix": None,
    }]


def test_no_onboarding_for_an_up_to_date_or_already_subscribed_repository(world, context, latest):
    context = dataclasses.replace(context, sources=[OPENAI, AXIOS])
    world.add(7, "acme/app", {"requirements.txt": "openai==3.68.0\n"})
    route("installation", install_payload(7, "acme/app"), context)
    assert not onboarding_file(context, "acme/app").exists()  # nothing to catch up on

    world.files["acme/app"]["requirements.txt"] = "openai==3.50.0\n"
    route("installation", install_payload(7, "acme/app", action="new_permissions_accepted"), context)
    assert not onboarding_file(context, "acme/app").exists()  # only on the first subscription


# -- a push that adds a watched package ---------------------------------------------


def added_file(context, repository, integration):
    return context.subscribers.parent / "outbox" / f"onboarding.{repository.replace('/', '__')}+{integration}.json"


def test_a_push_that_adds_a_package_behind_its_latest_starts_a_review_of_that_package(world, connected):
    context, started = connected
    # The full review of an earlier connection, still queued: must not be replaced.
    full = onboarding_file(context, "acme/app")
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text('{"repository": "acme/app", "onboarding": {"packages": []}}\n')

    world.files["acme/app"]["web/package.json"] = json.dumps({"dependencies": {"axios": "1.2.0"}})
    lines = route("push", push_payload("acme/app", added=["web/package.json"]), context)

    assert lines[-1].endswith("; added-package review started: axios 1.2.0 → 1.9.0")
    assert started == ["acme/app"]
    message = json.loads(added_file(context, "acme/app", "axios").read_text())
    assert message["onboarding"]["key"] == "axios"
    assert [p["integration"] for p in message["onboarding"]["packages"]] == ["axios"]  # not openai
    assert json.loads(full.read_text())["onboarding"]["packages"] == []  # untouched


@pytest.mark.parametrize("dependency", ["1.9.0", "^1.0.0"], ids=["at-latest", "no-exact-version"])
def test_no_review_for_an_added_package_that_is_not_behind(world, connected, dependency):
    context, started = connected
    world.files["acme/app"]["web/package.json"] = json.dumps({"dependencies": {"axios": dependency}})
    lines = route("push", push_payload("acme/app", added=["web/package.json"]), context)

    assert "axios" in entries(context)["acme/app"]["integrations"]  # watched from now on
    assert "review" not in lines[-1] and not started
    assert not list((context.subscribers.parent / "outbox").glob("onboarding.*"))


def test_a_push_that_only_changes_a_pin_starts_nothing(world, connected):
    context, started = connected
    world.files["acme/app"]["requirements.txt"] = "openai==3.60.0\n"  # behind, but not newly added
    route("push", push_payload("acme/app", modified=["requirements.txt"]), context)
    assert not started and not onboarding_file(context, "acme/app").exists()


def test_sync_does_not_review_added_packages(world, connected):
    """app-sync and install events see the same difference when Bridgewatch starts watching a package."""
    context, started = connected
    world.files["acme/app"]["web/package.json"] = json.dumps({"dependencies": {"axios": "1.2.0"}})
    # The repository re-added to the installation: sync_repository runs, without review_added.
    route("installation_repositories", {"action": "added", "installation": {"id": 7},
                                        "repositories_added": [{"full_name": "acme/app"}]}, context)
    assert "axios" in entries(context)["acme/app"]["integrations"] and not started


# -- on-demand reviews ------------------------------------------------------------


def comment_payload(repository, body, association="COLLABORATOR", user_type="User"):
    return {"action": "created", "installation": {"id": 7}, "repository": {"full_name": repository},
            "issue": {"number": 4},
            "comment": {"body": body, "author_association": association,
                        "user": {"login": "someone", "type": user_type}}}


@pytest.fixture
def connected(world, context, latest, monkeypatch):
    """A repository connected while up to date: no review queued yet."""
    context = dataclasses.replace(context, sources=[OPENAI, AXIOS])
    started = []
    monkeypatch.setattr(installations.onboarding_job, "launch_onboarding", lambda r: started.append(r) or "job-1")
    world.add(7, "acme/app", {"requirements.txt": "openai==3.68.0\n"})
    route("installation", install_payload(7, "acme/app"), context)
    assert not started
    return context, started


def test_review_now_rereads_the_repository_and_starts_one_review(world, connected):
    context, started = connected
    world.files["acme/app"]["requirements.txt"] = "openai==3.60.0\n"  # behind now (e.g. after a revert)
    result = installations.request_review(context.app, "ACME/app", context.sources, context.subscribers)
    assert result.started and result.message == "Review started: openai 3.60.0 → 3.68.0."
    assert started == ["acme/app"] and onboarding_file(context, "acme/app").exists()

    # A second request within the cooldown is refused, wherever it comes from.
    again = installations.request_review(context.app, "acme/app", context.sources, context.subscribers)
    assert not again.started and again.message == "Reviewed recently; available again in 30 min."
    assert started == ["acme/app"]


def test_review_now_refusals(world, connected, tmp_path):
    context, started = connected
    review = installations.request_review
    up_to_date = review(context.app, "acme/app", context.sources, context.subscribers)
    assert not up_to_date.started and up_to_date.message == "Up to date: nothing to review."
    assert "Not connected" in review(context.app, "acme/other", context.sources, context.subscribers).message
    subscribe(Discovery("me/by-hand", "main", "c" * 40, integrations={"openai": [Dependency("pypi", "openai", "r")]}),
              context.sources, delivery="hosted", path=context.subscribers)
    assert "Install the Bridgewatch GitHub App" in review(context.app, "me/by-hand", context.sources, context.subscribers).message
    assert started == []


def test_a_collaborators_comment_starts_a_review_and_gets_a_reply(world, connected):
    context, started = connected
    world.files["acme/app"]["requirements.txt"] = "openai==3.60.0\n"
    (line,) = route("issue_comment", comment_payload("acme/app", "/bridgewatch review please"), context)
    assert "Review started: openai 3.60.0 → 3.68.0." in line and started == ["acme/app"]
    ((repository, number, body),) = world.comments
    assert (repository, number) == ("acme/app", 4) and body.startswith("Bridgewatch: Review started: openai 3.60.0 → 3.68.0.")


@pytest.mark.parametrize("body, association, user_type, replies", [
    ("thanks!", "COLLABORATOR", "User", 0),  # not a command
    ("/bridgewatch review", "COLLABORATOR", "Bot", 0),  # never react to bots (or ourselves)
    ("/bridgewatch review", "NONE", "User", 1),  # a stranger: told why, nothing started
])
def test_other_comments_start_nothing(world, connected, body, association, user_type, replies):
    context, started = connected
    world.files["acme/app"]["requirements.txt"] = "openai==3.60.0\n"
    route("issue_comment", comment_payload("acme/app", body, association, user_type), context)
    assert started == [] and len(world.comments) == replies
    if replies:
        assert "Only the repository's owners" in world.comments[0][2]


def test_the_review_endpoint():
    calls = []

    def review(repository):
        calls.append(repository)
        return installations.ReviewResult(True, "queued")

    client = TestClient(create_app(SECRET, lambda event, payload: [], review=review))
    assert client.post("/api/review", json={"repository": "acme/app"}).json() == {"started": True, "message": "queued"}
    assert client.post("/api/review", json={"repository": "../etc"}).status_code == 400
    assert calls == ["acme/app"]
    # Without a review function (tests, older setups) there is no endpoint.
    assert TestClient(create_app(SECRET, lambda e, p: [])).post("/api/review", json={}).status_code in (404, 405)

