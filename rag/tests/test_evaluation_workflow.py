"""Workflow failures must retain evidence without publishing success metrics."""

import hashlib
import json

import pytest
import run_evaluation


@pytest.fixture
def dataset(tmp_path):
    corpus = tmp_path / "dataset/corpus"
    corpus.mkdir(parents=True)
    text = b"# API\n\nThe API returns an identifier.\n"
    (corpus / "api.md").write_bytes(text)
    (corpus / "manifest.json").write_text(json.dumps([{
        "source_uri": "https://example.com/api", "source_type": "external", "provider": "example",
        "title": "API", "snapshot_path": "api.md", "sha256": hashlib.sha256(text).hexdigest(),
    }]))
    (tmp_path / "dataset/queries.jsonl").write_text(json.dumps({
        "id": "query-1", "query": "What does the API return?", "split": "test",
        "source_type": "external", "provider": "example",
        "expected_evidence": [{"source_uri": "https://example.com/api", "contains": ["returns an identifier"]}],
    }) + "\n")
    params = tmp_path / "params.yaml"
    params.write_text("retrieval:\n  mode: hybrid\n  limit: 5\nevaluation:\n  split: test\n")
    return corpus.parent, params


def test_collection_identifies_corpus_and_model_not_ranking(dataset, monkeypatch):
    data, params = dataset
    first = run_evaluation.load_plan(data, params)
    params.write_text(params.read_text().replace("hybrid", "vector"))
    second = run_evaluation.load_plan(data, params)
    assert first["collection"] == second["collection"]
    monkeypatch.setenv("EMBEDDING_MODEL", "different-embedding")
    assert run_evaluation.load_plan(data, params)["collection"] != first["collection"]


def test_corrupted_snapshot_fails_before_any_process(dataset):
    data, params = dataset
    (data / "corpus/api.md").write_text("changed")
    with pytest.raises(ValueError, match="hash mismatch"):
        run_evaluation.load_plan(data, params)


@pytest.mark.parametrize("contents", [
    "retrieval:\n  mode: hybrid\n  limit: 2\n",
    "retrieval:\n  mode: hybrid\n  candidates: 1\n",
    "retrieval:\n  mode: hybrid\n  rrf_k: false\n",
    "retrieval:\n  mode: unknown\n",
    "retrieval:\n  mode: hybrid\nevaluation:\n  split: train\n",
])
def test_invalid_settings_fail_before_process_or_output(dataset, tmp_path, monkeypatch, contents):
    data, params = dataset
    params.write_text(contents)
    output = tmp_path / "result"
    monkeypatch.setattr(run_evaluation, "run_stage", lambda *a: pytest.fail("invalid inputs caused a SQL stage"))
    with pytest.raises(ValueError):
        run_evaluation.main(["--dataset", str(data), "--params", str(params), "--output", str(output)])
    assert not output.exists()


def test_invalid_labels_fail_before_process_or_output(dataset, tmp_path, monkeypatch):
    data, params = dataset
    queries = data / "queries.jsonl"
    query = json.loads(queries.read_text())
    query["expected_evidence"][0]["contains"] = ["this evidence is absent"]
    queries.write_text(json.dumps(query) + "\n")
    output = tmp_path / "result"
    monkeypatch.setattr(run_evaluation, "run_stage", lambda *a: pytest.fail("invalid labels caused a SQL stage"))
    with pytest.raises(ValueError, match="anchor missing"):
        run_evaluation.main(["--dataset", str(data), "--params", str(params), "--output", str(output)])
    assert not output.exists()


def test_collection_changes_when_ingestion_code_changes(dataset, tmp_path, monkeypatch):
    data, params = dataset
    script = tmp_path / "repo/rag/scripts/ingest.py"
    script.parent.mkdir(parents=True)
    normalizer = tmp_path / "repo/rag/src/bridgewatch_rag/documents.py"
    normalizer.parent.mkdir(parents=True)
    normalizer.write_text("first normalizer")
    script.write_text("first chunker implementation")
    monkeypatch.setattr(run_evaluation, "ROOT", tmp_path / "repo")
    before = run_evaluation.load_plan(data, params)
    script.write_text("modified chunker implementation")
    after = run_evaluation.load_plan(data, params)
    assert before["collection"] != after["collection"]


def test_stage_failure_stops_workflow_and_keeps_failure_report(dataset, tmp_path, monkeypatch):
    data, params = dataset
    output = tmp_path / "result/run"
    monkeypatch.setenv("SOURCE_COMMIT", "a" * 40)
    calls = []

    def failed_stage(name, command, directory, env):
        calls.append(name)
        return {"name": name, "returncode": 1}

    monkeypatch.setattr(run_evaluation, "run_stage", failed_stage)
    assert run_evaluation.main(["--dataset", str(data), "--params", str(params), "--output", str(output)]) == 1
    report = json.loads((output / "pipeline.json").read_text())
    assert report["success"] is False
    assert calls == ["01-schema"]
    assert not (output.parent / "metrics.json").exists()


def test_dry_run_does_not_create_results_or_call_cloud(dataset, tmp_path, monkeypatch, capsys):
    data, params = dataset
    output = tmp_path / "result"
    monkeypatch.setattr(run_evaluation, "run_stage", lambda *a: pytest.fail("executed a dry run"))
    assert run_evaluation.main(["--dataset", str(data), "--params", str(params), "--output", str(output), "--dry-run"]) == 0
    assert not output.exists()
    assert json.loads(capsys.readouterr().out)["executed"] is False


def test_failed_new_run_removes_stale_success_metrics(dataset, tmp_path, monkeypatch):
    data, params = dataset
    output = tmp_path / "result/new-run"
    output.parent.mkdir()
    metrics = output.parent / "metrics.json"
    metrics.write_text('{"hybrid": {"hit_at_1": 1.0}}')
    monkeypatch.setenv("SOURCE_COMMIT", "a" * 40)
    monkeypatch.setattr(run_evaluation, "run_stage", lambda *a: {"name": "failed", "returncode": 1})
    assert run_evaluation.main(["--dataset", str(data), "--params", str(params), "--output", str(output)]) == 1
    assert not metrics.exists()
    assert json.loads((output / "pipeline.json").read_text())["success"] is False


def test_revision_failure_still_writes_a_failed_report(dataset, tmp_path, monkeypatch):
    data, params = dataset
    output = tmp_path / "result/run"
    monkeypatch.delenv("SOURCE_COMMIT", raising=False)
    monkeypatch.setattr(run_evaluation.subprocess, "check_output", lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError("git unavailable")))
    assert run_evaluation.main(["--dataset", str(data), "--params", str(params), "--output", str(output)]) == 1
    report = json.loads((output / "pipeline.json").read_text())
    assert report["success"] is False
    assert report["stages"] == []
    assert "git unavailable" in report["error"]
