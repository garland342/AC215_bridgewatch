import hashlib
import json

import watch_repo

from bridgewatch_rag import snapshots


def test_repo_watch_refreshes_only_declared_and_verifies_replayed_bytes(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "requirements.txt").write_text("openai\nrequests\n")
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps([{"ecosystem": "pypi", "name": "openai", "repository": "openai/openai-python",
                                    "path": "CHANGELOG.md"}]))
    data = b"# test fixture"
    sha = "e" * 40
    def fetch(url, *, github_api=False):
        if github_api:
            assert "openai/openai-python/commits?path=CHANGELOG.md" in url
            return json.dumps([{"sha": sha, "commit": {"committer": {"date": "2025-01-01T00:00:00Z"}}}]).encode()
        assert sha in url
        return data
    monkeypatch.setattr(watch_repo, "fetch", fetch)
    dest = tmp_path / "output"
    for _ in range(2):
        result = watch_repo.refresh(repo, catalog, dest)
        assert result["unmonitored"] == [{"ecosystem": "pypi", "name": "requests"}]
    manifest = dest / "manifest.json"
    entry, = snapshots.load_manifest(manifest)
    assert snapshots.read_snapshot_bytes(entry, manifest) == data
    assert entry["sha256"] == hashlib.sha256(data).hexdigest()
    assert len(list(dest.glob("*.md"))) == 1


def test_release_tag_resolves_to_commit_before_reading(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "package.json").write_text('{"dependencies":{"axios":"1.7.9"}}')
    catalog = tmp_path / "sources.json"
    catalog.write_text(json.dumps([{"ecosystem": "npm", "name": "axios", "repository": "axios/axios",
                                    "track": "releases", "path": "CHANGELOG.md"}]))
    sha = "d" * 40

    def fetch(url, *, github_api=False):
        if url.endswith("/releases/latest"):
            return b'{"tag_name":"v1.7.9"}'
        if url.endswith("/commits/v1.7.9"):
            return json.dumps({"sha": sha, "commit": {"committer": {"date": "2025-01-01T00:00:00Z"}}}).encode()
        assert sha in url and not github_api
        return b"# Fixture"

    monkeypatch.setattr(watch_repo, "fetch", fetch)
    watch_repo.refresh(repo, catalog, tmp_path / "out")
    entry, = snapshots.load_manifest(tmp_path / "out/manifest.json")
    assert entry["sdk_version"] == "1.7.9" and entry["commit_sha"] == sha
