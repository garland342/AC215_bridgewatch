"""Exercise the GitHub worker with fake GitHub and advisory responses only."""

import hashlib
import json
from contextlib import nullcontext

import httpx
import pytest
from test_security import FakeFeeds, write_uv

from bridgewatch_monitor import cli
from bridgewatch_monitor.github import GitHubClient, GitHubError
from bridgewatch_monitor.github_app import GitHubApp
from bridgewatch_monitor.security import cli as security_cli


class App:
    commit = "a" * 40

    def __init__(self, files):
        self.files = files
        self.calls = []
        self.denied = False

    def client_for(self, installation, repository):
        assert installation == 123
        assert repository == "org/demo"
        return GitHubClient("fixture", transport=httpx.MockTransport(self.respond))

    def respond(self, request):
        assert request.headers["authorization"] == "Bearer fixture"
        path = request.url.path.removeprefix("/repos/org/demo/")
        self.calls.append(path)
        if self.denied:
            return httpx.Response(403, json={"message": "sensitive detail"})
        if path == "commits/HEAD":
            return httpx.Response(200, text=self.commit)
        if path == f"git/trees/{self.commit}":
            return httpx.Response(200, json={"tree": [
                {"path": name, "mode": "100644", "size": len(content), "type": "blob", "sha": hashlib.sha256(content).hexdigest()[:40]}
                for name, content in self.files.items()
            ]})
        assert path.startswith("git/blobs/")
        return httpx.Response(200, content=next(b for b in self.files.values() if hashlib.sha256(b).hexdigest()[:40] == path.split("/")[-1]))


@pytest.fixture
def worker(tmp_path, monkeypatch):
    roster = tmp_path / "subscribers.json"
    roster.write_text(json.dumps({"subscribers": [{
        "repository": "org/demo", "installation_id": 123, "delivery": "hosted",
        "integrations": ["openai"], "since": "2026-11-26T00:00:00Z",
    }]}))
    snapshot = tmp_path / "public.json"
    github = App({"app/uv.lock": (write_uv(tmp_path / "repo") / "uv.lock").read_bytes(),
                  "src/main.py": b"unrelated", "node_modules/test/package.json": b"ignored"})
    feeds = FakeFeeds()
    monkeypatch.setattr(GitHubApp, "from_env", lambda *, contents_read_only: nullcontext(github) if contents_read_only else None)
    monkeypatch.setattr(security_cli, "Feeds", lambda *args: feeds)

    def run(expected):
        code = cli.main(["security-check", "--data-dir", str(tmp_path), "--github-subscribers", str(roster),
                         "--snapshot", str(snapshot)])
        assert code == expected
        return json.loads(snapshot.read_text())["repositories"]

    return github, feeds, roster, run


def test_github_inventory_cache_and_lifecycle(worker):
    github, feeds, roster, run = worker
    row, = run(3)
    assert row["repo_id"] == "org/demo"
    assert row["findings"][0]["locations"] == ["app/uv.lock"]
    assert len(github.calls) == 3
    github.calls.clear()
    # The inventory stays cached while advisory matches change.
    record, feeds.record = feeds.record, None
    assert run(0)[0]["findings"] == []
    assert github.calls == ["commits/HEAD"]
    feeds.osv = lambda deps: {("PyPI", "demo-pkg", "1.2.0"): [record]}
    github.commit = "b" * 40
    github.files["app/uv.lock"] = github.files["app/uv.lock"].replace(b"1.2.0", b"1.2.1")
    assert run(0)[0]["findings"] == []
    assert f"git/trees/{github.commit}" in github.calls
    roster.write_text('{"subscribers":[]}')
    assert run(0) == []


def test_unavailable_github_inventory_keeps_evidence(worker):
    github, _, _, run = worker
    original = run(3)[0]
    github.denied = True
    row, = run(1)
    assert not row["scan_complete"]
    assert row["findings"] == original["findings"]
    assert "sensitive detail" not in json.dumps(row)
    assert "Contents read permission" in row["inventory"]["issues"][0]["reason"]


def test_reinstalled_app_recovers_without_changing_roster(worker, monkeypatch):
    github, _, roster, run = worker
    original = roster.read_bytes()
    client_for = github.client_for

    def client(installation, repository):
        if installation == 123:
            raise GitHubError("removed installation", 404)
        assert installation == 456
        return client_for(123, repository)

    monkeypatch.setattr(github, "client_for", client)
    monkeypatch.setattr(github, "installation_for", lambda name: 456, raising=False)
    assert run(3)[0]["findings"]
    assert original == roster.read_bytes()


def test_missing_installation_gives_specific_next_step(worker, monkeypatch):
    github, _, roster, run = worker
    data = json.loads(roster.read_text())
    del data["subscribers"][0]["installation_id"]
    roster.write_text(json.dumps(data))

    def missing(name):
        raise GitHubError("sensitive detail", 404)

    monkeypatch.setattr(github, "installation_for", missing, raising=False)
    row, = run(1)
    assert "App installation" in row["inventory"]["issues"][0]["reason"]
    assert not row["scan_complete"] and "sensitive detail" not in json.dumps(row)


def test_github_requirements_include_and_bounds(worker):
    github, _, _, run = worker
    github.files = {"app/requirements.txt": b"-r ../pins.in", "pins.in": b"Demo_Pkg==1.2.0"}
    row, = run(1)  # manifest-only
    assert row["findings"][0]["locations"] == ["pins.in"]
    github.commit = "c" * 40
    github.files = {"../requirements.txt": b"escape"}
    row, = run(1)
    assert row["inventory"]["package_versions"] == 0
    assert github.calls[-1].startswith("git/trees/")


def test_npm_source_override_detected_without_reading_credentials(worker):
    github, _, _, run = worker
    github.files = {".npmrc": b"private configuration", "web/package.json": b'{"dependencies":{"demo":"1.0.0"}}'}
    row, = run(1)
    assert row["inventory"]["package_versions"] == 0
    assert any(".npmrc" in issue["reason"] for issue in row["inventory"]["issues"])
    assert "git/blobs/" + hashlib.sha256(github.files[".npmrc"]).hexdigest()[:40] not in github.calls


def test_inventory_cache_tracks_includes_and_unrelated_commits(worker):
    github, _, _, run = worker
    github.files = {"requirements.txt": b"-r pins.in", "pins.in": b"Demo_Pkg==1.2.0"}
    assert run(1)[0]["findings"]
    github.calls.clear()
    github.commit = "b" * 40
    github.files["README.md"] = b"unrelated"
    assert run(1)[0]["inventory"]["commit"] == github.commit
    assert not any("blobs/" in path or "generate-report" in path for path in github.calls)
    github.commit = "c" * 40
    del github.files["pins.in"]
    assert run(1)[0]["inventory"]["package_versions"] == 0
    github.commit = "d" * 40
    github.files["pins.in"] = b"Demo_Pkg==1.2.1"
    assert run(1)[0]["inventory"]["package_versions"] == 1


def test_cloud_security_publication(worker, tmp_path, monkeypatch):
    from unittest.mock import Mock

    from google.cloud import storage

    _, feeds, roster, _ = worker
    times = iter(["2026-10-01T00:00:00Z", "2026-10-01T00:05:00Z", "2026-10-01T00:10:00Z", "2026-10-01T00:15:00Z"])
    monkeypatch.setattr(security_cli, "now", lambda: next(times))
    store = security_cli.SecurityStore(tmp_path)
    store.put("cve_checkpoint", "2026-10-01T00:00:00Z")
    store.close()
    client = Mock()
    monkeypatch.setattr(storage, "Client", lambda: client)
    bucket = client.bucket.return_value
    subscribers, report, beat = Mock(), Mock(), Mock()
    subscribers.download_as_bytes.return_value = roster.read_bytes()
    bucket.blob.side_effect = {"subscribers.json": subscribers, "security-report.json": report,
                               "security-report.json.heartbeat.json": beat}.__getitem__
    bucket.get_blob.return_value = None
    args = ["security-check", "--data-dir", str(tmp_path), "--state-bucket", "fixture"]
    assert cli.main(args) == 3
    original = json.loads(report.upload_from_string.call_args.args[0])
    assert original["repositories"][0]["findings"]
    assert "files" not in original["repositories"][0]["inventory"]
    bucket.get_blob.return_value = report
    assert cli.main(args) == 3
    report.upload_from_string.assert_called_once()
    assert json.loads(beat.upload_from_string.call_args.args[0]) == {
        "snapshot_id": original["snapshot_id"], "checked_at": "2026-10-01T00:05:00Z"}
    feeds.record = None
    assert cli.main(args) == 0
    assert report.upload_from_string.call_count == 2
    assert not json.loads(report.upload_from_string.call_args.args[0])["repositories"][0]["findings"]
    subscribers.download_as_bytes.side_effect = OSError("unavailable")
    assert cli.main(args) == 2
    assert report.upload_from_string.call_count == 2
    beat.upload_from_string.assert_called_once()
    subscribers.upload_from_string.assert_not_called()
