import json
import sys

import pytest

import ingest


@pytest.mark.parametrize("scope", [None, ingest.REPO])
def test_custom_manifest_cannot_overwrite_default_scope(monkeypatch, scope):
    arguments = ["ingest.py", "--manifest", "not-read.json", "--dry-run"]
    if scope is not None:
        arguments.extend(["--repo-id", scope])
    monkeypatch.setattr(sys, "argv", arguments)
    with pytest.raises(SystemExit) as error:
        ingest.main()
    assert error.value.code == 2


def test_unsupported_specs_are_skipped_without_fetching(tmp_path, monkeypatch, capsys):
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps([{
        "format": "openapi_json", "source_type": "external",
        "source_uri": "https://example.invalid/spec.json", "title": "Specification",
    }]))
    monkeypatch.setattr(sys, "argv", ["ingest.py", "--manifest", str(path), "--repo-id", "isolated-test", "--dry-run"])
    monkeypatch.setattr(ingest, "source_commit", lambda: "test-revision")
    monkeypatch.setattr(ingest, "read_source", lambda source: pytest.fail("Unsupported specs must not be fetched"))
    ingest.main()
    output = capsys.readouterr().out
    assert "Skipping 1 sources" in output
    assert "Dry run complete: 0 chunks" in output
