import sys

import pytest

import common
import search
from ingest import digest, embedding_input


def test_new_release_reuses_unchanged_embedding_input():
    older = {"document_key": "provider/sdk:CHANGELOG.md", "title": "SDK changelog (v1, Monday)"}
    newer = {**older, "title": "SDK changelog (v2, Tuesday)"}
    original = embedding_input(older, "Old release", "Unchanged migration instructions")
    updated = embedding_input(newer, "Old release", "Unchanged migration instructions")
    assert digest(original) == digest(updated)
    assert digest(original) != digest(embedding_input(newer, "Old release", "Changed instructions"))


def test_unversioned_sources_keep_the_existing_title_context():
    assert embedding_input({"title": "Architecture"}, "Storage", "Text") == "Architecture\nSection: Storage\n\nText"


def test_source_commit_uses_container_revision(monkeypatch):
    monkeypatch.setenv("SOURCE_COMMIT", "example-revision")
    monkeypatch.setattr(common.subprocess, "check_output", lambda *a, **k: pytest.fail("Git should not run"))
    assert common.source_commit() == "example-revision"


def test_source_commit_missing_git_is_actionable(monkeypatch):
    monkeypatch.delenv("SOURCE_COMMIT", raising=False)
    def missing(*args, **kwargs):
        raise FileNotFoundError("git")
    monkeypatch.setattr(common.subprocess, "check_output", missing)
    with pytest.raises(RuntimeError, match="SOURCE_COMMIT"):
        common.source_commit()


def test_search_cli_forwards_scope_and_limit(monkeypatch):
    observed = {}
    def fake_search(query, source, **kwargs):
        observed.update(query=query, source=source, **kwargs)
        return []
    monkeypatch.setattr(search, "search", fake_search)
    monkeypatch.setattr(sys, "argv", ["search.py", "Question", "--source", "external", "--repo-id", "upstream-monitor", "--limit", "5"])
    search.main()
    assert observed == {"query": "Question", "source": "external", "repo": "upstream-monitor", "limit": 5}


def test_search_cli_rejects_nonpositive_limit(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["search.py", "Question", "--limit", "0"])
    with pytest.raises(SystemExit) as error:
        search.main()
    assert error.value.code == 2
