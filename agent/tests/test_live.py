import asyncio
import hashlib
import json
from collections import Counter

import pytest

from bridgewatch_agent import live


@pytest.fixture
def checkout(tmp_path):
    repo = tmp_path / "target"
    repo.mkdir()
    live.git(repo, "init", "-q")
    (repo / "app.py").write_text("sdk.old()\n")
    live.git(repo, "add", "app.py")
    live.git(repo, "-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "initial")
    docs = tmp_path / "docs"
    docs.mkdir()
    data = b"Use sdk.new()"
    (docs / "snapshot.md").write_bytes(data)
    (docs / "manifest.json").write_text(
        json.dumps(
            [
                {
                    "commit_sha": "d" * 40,
                    "document_key": "sdk:docs",
                    "packages": [{"name": "sdk", "ecosystem": "pypi"}],
                    "source_uri": "https://example.org/docs",
                    "snapshot_path": "snapshot.md",
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            ]
        )
    )
    return repo, docs


@pytest.mark.parametrize("decision", ["edit", "keep", "blocked", "ambiguous"])
def test_review_replay_and_failures(checkout, monkeypatch, decision):
    repo, docs = checkout
    runs = []

    async def agent(task, *, extra_tools):
        runs.append(task)
        assert extra_tools[0]("https://example.org/docs")["text"] == "Use sdk.new()"
        edits = []
        if decision in {"edit", "ambiguous"}:
            edits = [{"path": "app.py", "before": "sdk.old()", "after": "sdk.new()"}]
        if decision == "ambiguous":
            edits.append({"path": "app.py", "before": "absent", "after": "error"})
        result = {"decision": "edit" if edits else decision, "reason": "fixture", "edits": edits}
        return json.dumps(result), Counter({"read_file": 1})

    monkeypatch.setattr(live, "run_agent", agent)
    if decision in {"ambiguous", "blocked"}:
        with pytest.raises(ValueError):
            asyncio.run(live.review(repo, docs))
        assert not live.git(repo, "status", "--porcelain")
        return
    assert asyncio.run(live.review(repo, docs)) == (decision == "edit")
    target = "sdk.new()" if decision == "edit" else "sdk.old()"
    assert live.git(repo, "show", ":app.py").decode().strip() == target
    live.git(repo, "-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "reviewed")
    assert not asyncio.run(live.review(repo, docs))
    assert len(runs) == 1
    assert not live.git(repo, "status", "--porcelain")


def test_rejects_git_metadata(checkout):
    repo, _ = checkout
    with pytest.raises(ValueError):
        live.stage_edits(repo, [live.Edit(path=".git/config", before="repositoryformatversion", after="x")])


def test_second_revision_uses_diff_against_last_review(checkout, monkeypatch):
    import io

    repo, docs = checkout
    manifest = docs / "manifest.json"
    (entry,) = json.loads(manifest.read_text())
    previous_data = b"Use sdk.old()\n"
    previous_commit = "e" * 40
    key = json.dumps([entry["document_key"], entry["packages"]], sort_keys=True)
    (repo / live.STATE).write_text(
        json.dumps(
            {
                key: {
                    "commit": previous_commit,
                    "sha256": hashlib.sha256(previous_data).hexdigest(),
                    "sdk_version": None,
                }
            }
        )
    )
    live.git(repo, "add", live.STATE)
    live.git(repo, "-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-qm", "previous")
    entry["source_uri"] = f"https://raw.githubusercontent.com/org/sdk/{entry['commit_sha']}/docs.md"
    manifest.write_text(json.dumps([entry]))

    def fetch(url, timeout):
        assert url == f"https://raw.githubusercontent.com/org/sdk/{previous_commit}/docs.md"
        return io.BytesIO(previous_data)

    async def agent(task, *, extra_tools):
        delta = extra_tools[0](entry["source_uri"], changes_only=True)["text"]
        assert "-Use sdk.old()" in delta and "+Use sdk.new()" in delta
        return '{"decision":"keep","reason":"unaffected","edits":[]}', Counter({"search_code": 1})

    monkeypatch.setattr(live, "urlopen", fetch)
    monkeypatch.setattr(live, "run_agent", agent)
    assert not asyncio.run(live.review(repo, docs))
    assert json.loads((repo / live.STATE).read_text())[key]["commit"] == entry["commit_sha"]
