import json
import sys

import pytest

import pipeline


def test_failed_child_keeps_its_output_and_exit_code(tmp_path, monkeypatch):
    (tmp_path / "rag").mkdir()
    monkeypatch.setattr(pipeline, "ROOT", tmp_path)
    result = pipeline.run_step("failed", ["-c", "print('diagnostic'); raise SystemExit(7)"], tmp_path)
    assert result["returncode"] == 7
    assert "diagnostic" in (tmp_path / "failed.log").read_text()


def test_pipeline_failure_writes_a_failed_run_report(tmp_path, monkeypatch):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/sources.json").write_text("[]")
    output = tmp_path / "evidence"
    monkeypatch.setattr(pipeline, "ROOT", tmp_path)
    monkeypatch.setattr(pipeline, "source_commit", lambda: "test-revision")
    monkeypatch.setattr(pipeline, "wait_for_database", lambda: None)
    monkeypatch.setattr(pipeline, "run_step", lambda name, args, path: {"name": name, "returncode": 7})
    monkeypatch.setattr(sys, "argv", ["pipeline.py", "--artifact-dir", str(output)])
    with pytest.raises(RuntimeError, match="01-init failed"):
        pipeline.main()
    report = json.loads((output / "run.json").read_text())
    assert report["success"] is False
    assert report["source_commit"] == "test-revision"
    assert report["steps"][0]["returncode"] == 7
    assert "01-init failed" in report["error"]


def test_code_fingerprint_changes_with_uncommitted_source(tmp_path, monkeypatch):
    scripts = tmp_path / "rag/scripts"
    scripts.mkdir(parents=True)
    path = scripts / "example.py"
    path.write_text("value = 1\n")
    monkeypatch.setattr(pipeline, "ROOT", tmp_path)
    before = pipeline.code_fingerprint()
    path.write_text("value = 2\n")
    assert pipeline.code_fingerprint() != before
