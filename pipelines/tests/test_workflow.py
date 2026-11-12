import importlib.util
import io
import json
from pathlib import Path
import sys
import tarfile

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from pipelines.workflow import compile_pipeline

spec = importlib.util.spec_from_file_location("cloud_workflow", ROOT / "rag/scripts/cloud_workflow.py")
cloud = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cloud)


@pytest.mark.parametrize("name,link", [("../../escape", False), ("/absolute", False), ("link", True), ("a\\b", False)])
def test_archive_rejects_traversal_and_links(tmp_path, name, link):
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        member = tarfile.TarInfo(name)
        if link:
            member.type = tarfile.SYMTYPE
            member.linkname = "../../outside"
        bundle.addfile(member, io.BytesIO())
    with pytest.raises(ValueError):
        cloud.safe_extract(archive, tmp_path / "out")
    assert not (tmp_path / "escape").exists()


def make_dataset(path):
    corpus = path / "corpus"
    corpus.mkdir(parents=True)
    source = corpus / "doc.md"
    source.write_text("# Snapshot\nFrozen evidence\n")
    (corpus / "manifest.json").write_text(json.dumps([{
        "source_uri": "https://example.com/doc", "snapshot_path": "doc.md",
        "sha256": cloud.sha256_file(source), "source_type": "external", "title": "Snapshot", "provider": "example",
    }]))
    (path / "queries.jsonl").write_text(json.dumps({
        "id": "q1", "query": "evidence", "split": "test", "source_type": "external",
        "expected_evidence": [{"source_uri": "https://example.com/doc", "contains": ["Frozen evidence"]}],
    }) + "\n")


def test_three_workers_exchange_artifacts_without_shared_filesystem(tmp_path, monkeypatch):
    dataset = tmp_path / "input"
    make_dataset(dataset)
    archive = tmp_path / "input.tar.gz"
    cloud.pack_directory(dataset, archive)
    checksum = cloud.sha256_file(archive)
    artifacts = {"gs://bucket/input": archive.read_bytes()}
    monkeypatch.setattr(cloud, "download", lambda uri, path: path.write_bytes(artifacts[uri]))
    monkeypatch.setattr(cloud, "upload", lambda path, uri, **kw: artifacts.__setitem__(uri, path.read_bytes()))
    import contextlib
    @contextlib.contextmanager
    def database(args):
        yield {"SOURCE_COMMIT": args.source_commit}
    monkeypatch.setattr(cloud, "database_environment", database)
    commands = []
    def command(argv, env):
        commands.append(argv)
        if "rag/scripts/evaluate.py" in argv:
            output = Path(argv[argv.index("--output") + 1])
            output.mkdir()
            (output / "run.json").write_text('{"success":true}\n')
            (output / "metrics.json").write_text('{"recall":1.0}\n')
    monkeypatch.setattr(cloud, "run_command", command)
    common = ["--dataset-sha256", checksum, "--run-id", "run", "--collection", "eval",
              "--source-commit", "abc"]
    assert cloud.main(["materialize", "--dataset-uri", "gs://bucket/input", "--output-uri", "gs://bucket/restored", *common]) == 0
    db = ["--project", "test", "--docs-bucket", "bucket", "--sql-connection-name", "p:r:i",
          "--db-password-secret", "projects/test/secrets/password/versions/1"]
    assert cloud.main(["ingest", "--dataset-uri", "gs://bucket/restored", "--output-uri", "gs://bucket/state", *common, *db]) == 0
    assert cloud.main(["evaluate", "--dataset-uri", "gs://bucket/restored", "--state-uri", "gs://bucket/state",
                       "--output-uri", "gs://bucket/report", *common, *db]) == 0
    assert json.loads(artifacts["gs://bucket/state"])["success"] is True
    assert len(commands) == 3
    output_bundle = tmp_path / "report.tar.gz"
    output_bundle.write_bytes(artifacts["gs://bucket/report"])
    cloud.safe_extract(output_bundle, tmp_path / "report")
    assert json.loads((tmp_path / "report/metrics.json").read_text())["recall"] == 1


def test_checksum_failure_prevents_any_stage_execution(tmp_path, monkeypatch):
    monkeypatch.setattr(cloud, "download", lambda uri, path: path.write_bytes(b"untrusted"))
    with pytest.raises(ValueError, match="checksum mismatch"):
        cloud.restore_dataset("gs://bucket/input", "a" * 64, tmp_path)


def test_dataset_pack_is_reproducible_when_filesystem_times_change(tmp_path):
    import os
    dataset = tmp_path / "dataset"
    make_dataset(dataset)
    first, second = tmp_path / "one.tar.gz", tmp_path / "two.tar.gz"
    cloud.pack_directory(dataset, first)
    for path in dataset.rglob("*"):
        os.utime(path, (1000, 1000))
    cloud.pack_directory(dataset, second)
    assert first.read_bytes() == second.read_bytes()


def test_compiled_pipeline_has_real_artifact_edges_and_no_caching(tmp_path):
    output = tmp_path / "pipeline.json"
    image = "us-east1-docker.pkg.dev/p/r/eval@sha256:" + "a" * 64
    compile_pipeline(str(output), image)
    spec = json.loads(output.read_text())
    tasks = spec["root"]["dag"]["tasks"]
    assert set(tasks) == {"materialize", "ingest", "evaluate"}
    assert tasks["ingest"]["inputs"]["artifacts"]["dataset"]["taskOutputArtifact"]["producerTask"] == "materialize"
    assert tasks["evaluate"]["inputs"]["artifacts"]["state"]["taskOutputArtifact"]["producerTask"] == "ingest"
    assert all(not task.get("cachingOptions", {}).get("enableCache", False) for task in tasks.values())
    executors = spec["deploymentSpec"]["executors"].values()
    assert all(executor["container"]["image"] == image for executor in executors)
    assert "db_password_secret" in spec["root"]["inputDefinitions"]["parameters"]
    assert "password_value" not in output.read_text()
