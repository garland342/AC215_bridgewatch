import io
import zipfile

import pytest
from fastapi.testclient import TestClient

from bridgewatch_rag import config
from bridgewatch_rag.main import app


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "REPO_STORAGE_DIR", tmp_path)
    return TestClient(app)


def zip_bytes(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return buffer.getvalue()


def upload(client, name="demo.zip", data=None):
    data = data if data is not None else zip_bytes({"demo/requirements.txt": "stripe==9.0\n", "demo/app.py": "print(1)\n"})
    return client.post("/repos", files={"file": (name, data, "application/zip")})


def test_upload_then_list_and_inspect(client, tmp_path):
    response = upload(client)
    assert response.status_code == 200
    body = response.json()
    assert body["archive"] == "demo.zip" and body["file_count"] == 2
    assert (tmp_path / body["repo_id"] / "src" / "demo" / "app.py").is_file()

    listing = client.get("/repos").json()
    assert listing["storage_dir"] == str(tmp_path)
    assert [repo["repo_id"] for repo in listing["repos"]] == [body["repo_id"]]

    detail = client.get(f"/repos/{body['repo_id']}").json()
    assert [entry["path"] for entry in detail["files"]] == ["demo/app.py", "demo/requirements.txt"]
    assert detail["truncated"] is False


def test_upload_rejects_non_archive_and_cleans_up(client, tmp_path):
    response = upload(client, name="notes.zip", data=b"not a zip")
    assert response.status_code == 400
    assert list(tmp_path.iterdir()) == []


def test_upload_filename_cannot_escape_storage(client, tmp_path):
    body = upload(client, name="../../escape.zip").json()
    assert body["archive"] == "escape.zip"
    assert (tmp_path / body["repo_id"] / "escape.zip").is_file()


def test_unknown_or_malformed_repo_id_is_404(client):
    assert client.get("/repos/" + "0" * 32).status_code == 404
    assert client.get("/repos/..").status_code == 404
