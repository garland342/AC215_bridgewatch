import hashlib
import json
import sys
from pathlib import Path

import freeze_corpus
import ingest
import pytest

from bridgewatch_rag.snapshots import corpus_fingerprint, load_manifest, read_snapshot


def make_snapshot(directory: Path, data: bytes = b"# A section\r\n\r\nPinned content.\r\n"):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "manifest.json"
    source = {
        "source_uri": "https://example.invalid/live-document.md",
        "source_type": "external",
        "provider": "example",
        "title": "Pinned example",
        "snapshot_path": "document.md",
        "sha256": hashlib.sha256(data).hexdigest(),
    }
    (directory / "document.md").write_bytes(data)
    path.write_text(json.dumps([source]), encoding="utf-8")
    return path, source


def test_snapshot_preserves_bytes_citation_and_manifest_relative_resolution(tmp_path, monkeypatch):
    path, source = make_snapshot(tmp_path / "corpus")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(ingest, "urlopen", lambda *a, **k: pytest.fail("Frozen data must never fetch a URL"))
    text = ingest.read_source(source, path)
    assert text == "# A section\r\n\r\nPinned content.\r\n"
    assert ingest.digest(text) == source["sha256"]
    assert source["source_uri"] == "https://example.invalid/live-document.md"


def test_modified_snapshot_fails_before_dry_run_can_ingest(tmp_path, monkeypatch):
    path, _ = make_snapshot(tmp_path / "corpus")
    (path.parent / "document.md").write_text("tampered", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["ingest.py", "--manifest", str(path), "--repo-id", "frozen-test", "--dry-run"])
    monkeypatch.setattr(ingest, "source_commit", lambda: "revision")
    monkeypatch.setattr(ingest, "chunk_document", lambda _: pytest.fail("Hash must be checked before chunking"))
    monkeypatch.setattr(ingest, "connect", lambda: pytest.fail("Must fail before any cloud writes"))
    with pytest.raises(ValueError, match="hash mismatch"):
        ingest.main()


@pytest.mark.parametrize("snapshot_path", ["../document.md", "/tmp/document.md", "folder/../../document.md", "C:/document.md", "folder\\document.md"])
def test_snapshot_rejects_paths_outside_manifest(tmp_path, snapshot_path):
    path, source = make_snapshot(tmp_path)
    source["snapshot_path"] = snapshot_path
    with pytest.raises(ValueError, match="snapshot_path"):
        read_snapshot(source, path)


def test_snapshot_rejects_symlink_escape(tmp_path):
    path, source = make_snapshot(tmp_path / "corpus")
    outside = tmp_path / "outside.md"
    outside.write_bytes(b"secret")
    (path.parent / "document.md").unlink()
    (path.parent / "document.md").symlink_to(outside)
    with pytest.raises(ValueError, match="outside"):
        read_snapshot(source, path)


def test_fingerprint_ignores_json_formatting_but_detects_modified_data(tmp_path):
    path, source = make_snapshot(tmp_path)
    before = corpus_fingerprint(path)
    path.write_text(json.dumps([source], indent=4), encoding="utf-8")
    assert corpus_fingerprint(path) == before
    data = b"New document content"
    (tmp_path / "document.md").write_bytes(data)
    source["sha256"] = hashlib.sha256(data).hexdigest()
    path.write_text(json.dumps([source]), encoding="utf-8")
    assert corpus_fingerprint(path) != before


def test_freeze_writes_original_bytes_and_refuses_overwrite(tmp_path, monkeypatch):
    monkeypatch.setattr(freeze_corpus, "ROOT", tmp_path)
    data = b"# Internal\r\n\r\nOriginal bytes.\r\n"
    (tmp_path / "internal.md").write_bytes(data)
    manifest = tmp_path / "sources.json"
    manifest.write_text(json.dumps([{
        "source_uri": "internal.md", "source_type": "internal",
        "title": "Internal", "provider": "bridgewatch",
    }]), encoding="utf-8")
    output = tmp_path / "frozen"
    report = freeze_corpus.freeze_corpus(manifest, output)
    sources = load_manifest(output / "manifest.json")
    assert (output / sources[0]["snapshot_path"]).read_bytes() == data
    assert sources[0]["source_uri"] == "internal.md"
    assert report["documents"] == 1
    assert report["corpus_sha256"] == corpus_fingerprint(output / "manifest.json")
    with pytest.raises(FileExistsError, match="already exists"):
        freeze_corpus.freeze_corpus(manifest, output)


def test_checked_in_labels_match_evidence_in_one_actual_chunk():
    """Catch stale labels and evidence spans that straddle chunk boundaries."""
    dataset = Path(__file__).resolve().parents[2] / "data/rag-eval"
    manifest = dataset / "corpus/manifest.json"
    if not manifest.exists():
        pytest.skip("Run dvc pull to materialize the evaluation corpus")
    sources = load_manifest(manifest)
    chunks = {
        source["source_uri"]: [text.casefold() for _, text in ingest.chunk_document(read_snapshot(source, manifest))]
        for source in sources
    }
    rows = [json.loads(line) for line in (dataset / "queries.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len({row["id"] for row in rows}) == len(rows)
    for row in rows:
        for evidence in row["expected_evidence"]:
            assert any(
                all(anchor.casefold() in chunk for anchor in evidence["contains"])
                for chunk in chunks[evidence["source_uri"]]
            ), f"{row['id']}: evidence anchors must all occur in one chunk"
