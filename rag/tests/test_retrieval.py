"""Tests for bridgewatch_rag.retrieval (hybrid documentation search).

Unit tests use a fake connection and a fake embedder, so they make no
database or Vertex AI calls. The `live` tests run the real SQL against Cloud
SQL and embed real questions; they only read, and run with `--live`.
"""
import importlib

import numpy as np
import pytest

from bridgewatch_rag import config, retrieval

DIMS = config.EMBEDDING_DIMENSIONS


def fake_embed(text):
    return [0.1] * DIMS


class FakeCursor:
    def __init__(self, rows, calls):
        self.rows, self.calls = rows, calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params):
        self.calls.append((sql, params))
        return self

    def fetchall(self):
        return self.rows


class FakeConnection:
    """Records each statement and returns canned rows."""

    def __init__(self, rows=()):
        self.rows, self.calls = list(rows), []

    def cursor(self, row_factory=None):
        return FakeCursor(self.rows, self.calls)


def row(**overrides):
    base = {
        "score": 0.03, "vector_rank": 1, "keyword_rank": 2, "distance": 0.21,
        "content": "Section: Changelog > [3.34.0](...) (2026-10-17) > Features\n\n* add things",
        "repo_id": "upstream-monitor", "source_type": "external",
        "source_uri": "https://raw.githubusercontent.com/openai/openai-python/3eb0837/CHANGELOG.md",
        "metadata": {
            "title": "openai/openai-python: CHANGELOG.md (v3.34.0, 2026-10-17)", "provider": "openai",
            "document_key": "openai/openai-python:CHANGELOG.md", "commit_sha": "3eb0837",
            "committed_at": "2026-10-17T20:30:00Z", "sdk_version": "3.34.0", "api_version": None,
        },
    }
    return {**base, **overrides}


def test_search_sends_filters_scope_and_vector_to_sql():
    connection = FakeConnection([row()])
    results = retrieval.search(
        "  openai 3.34.0 features  ", connection=connection, embed=fake_embed,
        provider="openai", limit=3, collections=["upstream-monitor"],
    )
    (sql, params), = connection.calls
    assert params["tenant"] == config.TENANT_ID
    assert params["collections"] == ["upstream-monitor"]
    assert params["model"] == config.EMBEDDING_MODEL
    assert params["provider"] == "openai"
    assert params["source_type"] == "external"  # the default: upstream docs only
    assert params["limit"] == 3
    assert params["keywords"] == "openai or 3.34.0 or features"  # query was stripped
    assert params["vector"].dtype == np.float32 and params["vector"].shape == (DIMS,)
    assert params["candidates"] == retrieval.CANDIDATES_PER_LIST and params["rrf_k"] == retrieval.RRF_K
    assert results[0].rank == 1 and results[0].sdk_version == "3.34.0"


def test_search_defaults_to_configured_collections(monkeypatch):
    monkeypatch.setattr(config, "SEARCH_COLLECTIONS", ("bridgewatch", "upstream-monitor"))
    connection = FakeConnection()
    assert retrieval.search("versioning", connection=connection, embed=fake_embed) == []
    assert connection.calls[0][1]["collections"] == ["bridgewatch", "upstream-monitor"]


def test_vector_mode_uses_same_scope_but_no_keyword_ranking(monkeypatch):
    monkeypatch.setattr(config, "RETRIEVAL_MODE", "vector")
    connection = FakeConnection([row()])
    retrieval.search("release", connection=connection, embed=fake_embed, candidates=17, rrf_k=30)
    sql, params = connection.calls[0]
    assert sql == retrieval.VECTOR_SEARCH_SQL
    assert "keyword_hits" not in sql and "ts_rank_cd" not in sql
    assert params["candidates"] == 17 and params["rrf_k"] == 30
    retrieval.search("release", connection=connection, embed=fake_embed, mode="hybrid")
    assert connection.calls[1][0] == retrieval.SEARCH_SQL


def test_serving_ranking_defaults_and_explicit_evaluation_overrides(monkeypatch):
    monkeypatch.setattr(config, "RETRIEVAL_CANDIDATES", 23)
    monkeypatch.setattr(config, "RETRIEVAL_RRF_K", 31)
    connection = FakeConnection()
    retrieval.search("release", connection=connection, embed=fake_embed)
    assert connection.calls[0][1]["candidates"] == 23
    assert connection.calls[0][1]["rrf_k"] == 31
    retrieval.search("release", connection=connection, embed=fake_embed, candidates=17, rrf_k=29)
    assert connection.calls[1][1]["candidates"] == 17
    assert connection.calls[1][1]["rrf_k"] == 29


@pytest.mark.parametrize("value", ["not-an-int", "1.5", "0", "-2", "10001"])
def test_invalid_ranking_environment_fails_clearly(monkeypatch, value):
    monkeypatch.setenv("RETRIEVAL_CANDIDATES", value)
    with pytest.raises(ValueError, match="RETRIEVAL_CANDIDATES must be an integer"):
        config._integer_setting("RETRIEVAL_CANDIDATES", 50)


@pytest.mark.parametrize("kwargs, message", [
    ({"query": "   "}, "empty"),
    ({"query": "x" * (retrieval.MAX_QUERY_CHARS + 1)}, "at most"),
    ({"limit": 0}, "between"),
    ({"limit": retrieval.MAX_LIMIT + 1}, "between"),
    ({"source_type": "public"}, "source_type"),
    ({"collections": []}, "collection"),
    ({"mode": "made-up"}, "mode"),
    ({"candidates": 2}, "candidates"),
    ({"candidates": True}, "candidates"),
    ({"rrf_k": 0}, "rrf_k"),
])
def test_invalid_requests_fail_before_any_network_call(kwargs, message):
    def embed_must_not_run(text):
        raise AssertionError("embedded an invalid request")

    connection = FakeConnection()
    arguments = {"query": "stripe customers", **kwargs}
    with pytest.raises(ValueError, match=message):
        retrieval.search(arguments.pop("query"), connection=connection, embed=embed_must_not_run, **arguments)
    assert connection.calls == []


def test_results_are_numbered_in_database_order():
    connection = FakeConnection([row(score=0.032), row(score=0.016, keyword_rank=None)])
    results = retrieval.search("features", connection=connection, embed=fake_embed)
    assert [(r.rank, r.score, r.keyword_rank) for r in results] == [(1, 0.032, 2), (2, 0.016, None)]


def test_hand_curated_documents_have_no_provenance_fields():
    curated = row(
        vector_rank=None, distance=None, repo_id="bridgewatch",
        source_uri="https://docs.stripe.com/api/customers/create.md",
        metadata={"title": "Stripe: Create a customer", "provider": "stripe"},
    )
    result = retrieval.to_result(1, curated)
    assert result.title == "Stripe: Create a customer" and result.provider == "stripe"
    assert result.collection == "bridgewatch"
    assert result.distance is None and result.vector_rank is None
    assert (result.document_key, result.commit_sha, result.committed_at, result.sdk_version) == (None,) * 4


@pytest.mark.parametrize("query, expected", [
    ("openai 3.34.0 image changes", "openai or 3.34.0 or image or changes"),
    ('"breaking change" -deprecated', "breaking or change or deprecated"),
    ("client.images.generate", "client.images.generate"),
    ('-- ""', ""),
])
def test_keyword_query_ors_words_and_drops_operators(query, expected):
    assert retrieval.keyword_query(query) == expected


def test_checked_vector_rejects_wrong_dimensions():
    assert retrieval.checked_vector([0.5] * DIMS).shape == (DIMS,)
    with pytest.raises(ValueError, match="dimensional"):
        retrieval.checked_vector([0.5] * 3)


def test_search_collections_setting_is_parsed_from_the_environment(monkeypatch):
    monkeypatch.setenv("SEARCH_COLLECTIONS", " bridgewatch , ,upstream-monitor,")
    try:
        assert importlib.reload(config).SEARCH_COLLECTIONS == ("bridgewatch", "upstream-monitor")
    finally:
        monkeypatch.delenv("SEARCH_COLLECTIONS")
        importlib.reload(config)


# Live checks against the real database and Vertex AI (read-only).

@pytest.fixture
def live_connection():
    with retrieval.connect() as connection:
        yield connection


@pytest.mark.live
def test_live_version_question_finds_that_versions_changelog_section(live_connection):
    results = retrieval.search(
        "openai 3.34.0 features", connection=live_connection,
        embed=retrieval.embed_query, provider="openai",
    )
    assert results and all(result.provider == "openai" for result in results)
    # The version only appears in chunk text, so this is the keyword list's job.
    assert "3.34.0" in results[0].content.splitlines()[0]
    assert results[0].keyword_rank is not None


@pytest.mark.live
def test_live_default_scope_returns_only_external_current_docs(live_connection):
    results = retrieval.search(
        "Where are uploaded repositories stored?", connection=live_connection,
        embed=retrieval.embed_query, limit=retrieval.MAX_LIMIT,
    )
    assert results and all(result.source_type == "external" for result in results)
    assert {result.collection for result in results} <= set(config.SEARCH_COLLECTIONS)


@pytest.mark.live
def test_live_session_is_read_only(live_connection):
    with pytest.raises(Exception, match="read-only"):
        live_connection.execute("CREATE TEMP TABLE should_not_exist (id int)")


def test_cross_encoder_reranks_with_provenance_and_score():
    from bridgewatch_rag.local_models import rerank
    hits = [retrieval.to_result(1, row(content="first")), retrieval.to_result(2, row(content="second"))]

    class Model:
        def rerank(self, query, passages, batch_size):
            assert query == "how" and passages[1].endswith("second")
            return [-.4, 1.3]

    best, = rerank("how", hits, 1, Model())
    assert best.content == "second" and best.rank == 1 and best.rerank_score == 1.3
    assert best.score == hits[1].score and best.source_uri == hits[1].source_uri
    assert rerank("how", [], 1, Model()) == []
