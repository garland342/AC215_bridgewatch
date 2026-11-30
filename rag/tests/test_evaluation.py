"""Grounded ranking metrics, frozen-data checks, and paired production paths."""

import hashlib
import json
import sys
from types import SimpleNamespace

import pytest

from bridgewatch_rag import config, evaluation, retrieval

URI = "https://example.org/frozen/release.md"
TEXT = "# Release 1.2\n\nThe new retry policy uses exponential backoff.\n"


def dataset(tmp_path, *, labels=None):
    root = tmp_path / "dataset"
    corpus = root / "corpus"
    corpus.mkdir(parents=True)
    (corpus / "release.md").write_text(TEXT, encoding="utf-8")
    entry = {"source_uri": URI, "source_type": "external", "provider": "example", "title": "Release",
             "snapshot_path": "release.md", "sha256": hashlib.sha256(TEXT.encode()).hexdigest()}
    (corpus / "manifest.json").write_text(json.dumps([entry]), encoding="utf-8")
    cases = [
        {"id": "retry-test", "query": "retry policy", "split": "test", "provider": None,
         "source_type": "external", "expected_evidence": labels if labels is not None else [
             {"source_uri": URI, "contains": ["retry policy", "exponential backoff"]}]},
        {"id": "missing-test", "query": "quantum microwave", "split": "test", "provider": None,
         "source_type": "external", "expected_evidence": []},
        {"id": "retry-dev", "query": "policy", "split": "dev", "provider": None,
         "source_type": "external", "expected_evidence": [{"source_uri": URI, "contains": ["backoff"]}]},
    ]
    (root / "queries.jsonl").write_text("".join(json.dumps(case) + "\n" for case in cases), encoding="utf-8")
    return root


def result(content=TEXT, uri=URI, rank=1):
    return retrieval.to_result(rank, {
        "score": .5, "vector_rank": rank, "keyword_rank": None, "distance": .2,
        "content": content, "source_uri": uri, "source_type": "external", "repo_id": "frozen",
        "metadata": {}, "document_id": "doc1", "chunk_position": 0,
    })


def test_metrics_require_uri_and_all_anchors_in_one_chunk():
    query = {"expected_evidence": [
        {"source_uri": URI, "contains": ["retry policy", "exponential backoff"]},
        {"source_uri": URI, "contains": ["second evidence"]},
    ]}
    results = [result(TEXT, "https://wrong.org"), result("retry policy"),
               result("exponential backoff"), result("RETRY  POLICY with exponential\nbackoff")]
    score = evaluation.score_query(query, results)
    assert score["evidence_first_ranks"] == [4, None]
    assert score["hit_at_1"] == 0 and score["hit_at_5"] == 1
    assert score["reciprocal_rank"] == .25 and score["evidence_recall_at_5"] == .5


def test_unanswerables_are_diagnostic_only_and_do_not_lower_ranking_metrics():
    positive = evaluation.score_query({"expected_evidence": [{"source_uri": URI, "contains": ["retry"]}]}, [result()])
    negative = evaluation.score_query({"expected_evidence": []}, [result()])
    for record in (positive, negative):
        record["retrieval_seconds"] = .2
    metrics = evaluation.aggregate([positive, negative])
    assert metrics["hit_at_1"] == metrics["mrr"] == metrics["evidence_recall_at_5"] == 1
    assert metrics["answerable_count"] == 1 and metrics["unanswerable_results_returned"] == 1
    assert negative["hit_at_5"] is None


def test_frozen_dataset_detects_edits_and_bad_labels(tmp_path):
    root = dataset(tmp_path)
    assert len(evaluation.load_dataset(root, "test").queries) == 2
    (root / "corpus/release.md").write_text(TEXT + "edited")
    with pytest.raises(ValueError, match="hash mismatch"):
        evaluation.load_dataset(root)


@pytest.mark.parametrize("label, message", [
    ({"source_uri": "https://outside.org", "contains": ["retry"]}, "outside frozen"),
    ({"source_uri": URI, "contains": ["invented anchor"]}, "anchor missing"),
    ({"source_uri": URI, "contains": []}, "nonempty literal"),
])
def test_labels_are_grounded_in_verified_snapshots(tmp_path, label, message):
    with pytest.raises(ValueError, match=message):
        evaluation.load_dataset(dataset(tmp_path, labels=[label]))


class FakeConnection:
    def __init__(self, *, stale=False, fail_search=False):
        self.calls = []
        self.stale = stale
        self.fail_search = fail_search

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self, **kwargs):
        connection = self

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def execute(self, sql, params):
                connection.calls.append((sql, params))
                self.sql = sql
                if connection.fail_search and "WITH scoped" in sql:
                    raise RuntimeError("database query failed")
                return self

            def fetchall(self):
                if "count(c.position)" in self.sql:
                    return [{"id": "doc1", "source_uri": URI, "repo_id": "frozen", "chunks": 1,
                             "content_hash": "stale" if connection.stale else hashlib.sha256(TEXT.encode()).hexdigest()}]
                if "c.input_hash" in self.sql:
                    return [{"document_id": "doc1", "position": 0, "input_hash": "test-input",
                             "embedding_model": config.EMBEDDING_MODEL, "content": TEXT,
                             "embedding": [.1] * config.EMBEDDING_DIMENSIONS, "source_uri": URI, "repo_id": "frozen"}]
                return [{"score": .4, "vector_rank": 1, "keyword_rank": None, "distance": .2,
                         "content": TEXT, "source_uri": URI, "source_type": "external", "repo_id": "frozen",
                         "metadata": {}, "document_id": "doc1", "chunk_position": 0}]

        return Cursor()


class FakeLive:
    last = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.metrics = {}
        FakeLive.last = self

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def log_params(self, params):
        self.params = params

    def log_metric(self, name, value):
        self.metrics[name] = value


def test_paired_modes_call_production_search_with_one_embedding_per_query(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "dvclive", SimpleNamespace(Live=FakeLive))
    calls = []
    connection = FakeConnection()

    def embed(text):
        calls.append(text)
        return [0.1] * config.EMBEDDING_DIMENSIONS

    report = evaluation.evaluate(dataset(tmp_path), tmp_path / "output", collections=["frozen"],
                                 modes=["vector", "hybrid"], embed=embed, connection_factory=lambda: connection)
    assert report["success"] and len(report["queries"]) == 4
    assert calls == ["retry policy", "quantum microwave"]
    sql_calls = [call for call in connection.calls if "WITH scoped" in call[0]]
    assert len(sql_calls) == 4
    assert sql_calls[0][0] == retrieval.VECTOR_SEARCH_SQL and sql_calls[1][0] == retrieval.SEARCH_SQL
    assert (sql_calls[0][1]["vector"] == sql_calls[1][1]["vector"]).all()
    assert [item["modes"] for item in report["execution_order"]] == [["vector", "hybrid"], ["hybrid", "vector"]]
    saved_vectors = json.loads((tmp_path / "output/query-embeddings.json").read_text())
    assert len(saved_vectors["queries"]) == 2
    assert saved_vectors["queries"][0]["vector_sha256"] == report["queries"][0]["query_vector_sha256"]
    assert json.loads((tmp_path / "output/document-vectors.json").read_text())["chunks"][0]["input_hash"] == "test-input"
    assert FakeLive.last.kwargs["save_dvc_exp"] is False and FakeLive.last.kwargs["dvcyaml"] is None
    assert FakeLive.last.metrics["vector/hit_at_5"] == 1
    metrics = json.loads((tmp_path / "output/metrics.json").read_text())
    assert metrics["hybrid"]["mrr"] == 1 and metrics["embedding_calls"] == 2
    assert (tmp_path / "output/report.html").exists()
    assert report["code_sha256"] and report["source_commit"]


@pytest.mark.parametrize("kwargs, message", [
    ({"stale": True}, "does not match frozen"),
    ({"fail_search": True}, "database query failed"),
])
def test_failed_evaluation_retains_failure_report_not_success_metrics(tmp_path, kwargs, message):
    output = tmp_path / "failed"
    with pytest.raises((ValueError, RuntimeError), match=message):
        evaluation.evaluate(dataset(tmp_path), output, collections=["frozen"], track=False,
                            connection_factory=lambda: FakeConnection(**kwargs),
                            embed=lambda _: [.1] * config.EMBEDDING_DIMENSIONS)
    report = json.loads((output / "run.json").read_text())
    assert report["success"] is False and message in report["error"]
    assert json.loads((output / "metrics.json").read_text()) == {}
    assert (output / "report.html").exists()


def test_tracking_dependency_cannot_silently_disappear(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "dvclive", None)
    with pytest.raises(RuntimeError, match="DVCLive tracking is required"):
        evaluation.evaluate(dataset(tmp_path), tmp_path / "out", collections=["frozen"])
    assert not json.loads((tmp_path / "out/run.json").read_text())["success"]


def test_real_dvclive_writes_metrics_and_report_without_saving_dvc_experiment(tmp_path, monkeypatch):
    pytest.importorskip("dvclive")
    monkeypatch.setenv("DVC_NO_ANALYTICS", "1")
    monkeypatch.setenv("DVCLIVE_LOGLEVEL", "ERROR")
    # The managed image has neither .git nor .dvc metadata in its working dir.
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "tracked"
    report = evaluation.evaluate(dataset(tmp_path), output, collections=["frozen"],
                                 connection_factory=FakeConnection,
                                 embed=lambda _: [.1] * config.EMBEDDING_DIMENSIONS)
    assert report["success"] and report["tracking_enabled"]
    logged = json.loads((output / "dvclive/metrics.json").read_text())
    assert logged["hybrid"]["hit_at_1"] == 1
    assert (output / "dvclive/report.html").exists()


def test_cli_resolves_paths_to_repo_and_preserves_configuration_failure(tmp_path, monkeypatch):
    import evaluate as cli

    monkeypatch.setattr(cli, "ROOT", tmp_path)
    (tmp_path / "bad.yaml").write_text("[not a mapping]")
    assert cli.repo_path("dataset") == tmp_path / "dataset"
    assert cli.main(["--collection", "frozen", "--params", "bad.yaml", "--output", "failed"]) == 1
    report = json.loads((tmp_path / "failed/run.json").read_text())
    assert report["success"] is False and "mapping" in report["error"]


@pytest.mark.live
def test_actual_postgres_vector_and_hybrid_ranking_with_fixed_embedding(tmp_path):
    """Actual SQL, isolated temp tables, synthetic embeddings; no Vertex calls.

    Run explicitly against the local PostgreSQL test DB with --live. These
    synthetic scores stay in pytest's temporary directory, never user evidence.
    """
    import psycopg
    from pgvector.psycopg import register_vector
    from psycopg.types.json import Jsonb

    root = dataset(tmp_path)
    vector = [1.0] + [0.0] * (config.EMBEDDING_DIMENSIONS - 1)
    weaker = [.8, .6] + [0.0] * (config.EMBEDDING_DIMENSIONS - 2)
    connection = psycopg.connect("", autocommit=True)
    try:
        register_vector(connection)
        connection.execute("""CREATE TEMP TABLE documents (
            id TEXT PRIMARY KEY, tenant_id TEXT, repo_id TEXT, source_uri TEXT,
            source_type TEXT, metadata JSONB, is_current BOOLEAN)""")
        connection.execute(f"""CREATE TEMP TABLE chunks (
            document_id TEXT, position INTEGER, embedding_model TEXT, input_hash TEXT,
            embedding vector({config.EMBEDDING_DIMENSIONS}), content TEXT,
            search_text TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', content)) STORED)""")
        connection.execute("INSERT INTO documents VALUES (%s,%s,%s,%s,%s,%s,TRUE)",
                           ("doc1", config.TENANT_ID, "frozen", URI, "external",
                            Jsonb({"content_hash": hashlib.sha256(TEXT.encode()).hexdigest()})))
        connection.execute("INSERT INTO chunks(document_id,position,embedding_model,embedding,content) VALUES (%s,%s,%s,%s,%s)",
                           ("doc1", 0, config.EMBEDDING_MODEL, vector, "Section: old guidance\nLegacy authentication notes."))
        connection.execute("INSERT INTO chunks(document_id,position,embedding_model,embedding,content) VALUES (%s,%s,%s,%s,%s)",
                           ("doc1", 1, config.EMBEDDING_MODEL, weaker, TEXT))
        report = evaluation.evaluate(root, tmp_path / "actual-sql", collections=["frozen"],
                                     modes=["vector", "hybrid"], track=False,
                                     connection_factory=lambda: connection, embed=lambda _: vector)
        assert report["success"]
        by_mode = {item["mode"]: item for item in report["queries"] if item["id"] == "retry-test"}
        assert by_mode["vector"]["evidence_first_ranks"] == [2]
        assert by_mode["hybrid"]["evidence_first_ranks"] == [1]
        assert by_mode["hybrid"]["results"][0]["chunk_position"] == 1
    finally:
        connection.close()


def test_all_required_evidence_and_calibration_use_separate_denominators():
    from stress_retrieval import choose_cutoff

    q = {"expected_evidence": [{"source_uri": URI, "contains": ["retry"]},
                               {"source_uri": URI, "contains": ["other"]}]}
    assert evaluation.score_query(q, [result()])["complete_evidence_at_5"] == 0
    assert evaluation.score_query(q, [result(), result("other")])["complete_evidence_at_5"] == 1
    positive = dict(evaluation.score_query(q, [result(), result("other")]), cutoff=None)
    negative = dict(evaluation.score_query({"expected_evidence": []}, [result()]), cutoff=None)
    dev = [positive, negative, {**positive, "cutoff": .6}, {**negative, "cutoff": .6, "result_count": 0}]
    assert choose_cutoff(dev) == .6 and choose_cutoff([positive]) is None
