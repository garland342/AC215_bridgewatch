import io
import zipfile

import psycopg
import pytest
from fastapi.testclient import TestClient

from bridgewatch_rag import config, retrieval
from bridgewatch_rag.main import app, get_embedder, get_search_connection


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
    assert response.json()["detail"] == "notes.zip is not a .zip or tar archive."
    assert str(tmp_path) not in response.text  # no server storage paths in the message
    assert list(tmp_path.iterdir()) == []


def test_upload_filename_cannot_escape_storage(client, tmp_path):
    body = upload(client, name="../../escape.zip").json()
    assert body["archive"] == "escape.zip"
    assert (tmp_path / body["repo_id"] / "escape.zip").is_file()


def test_unknown_or_malformed_repo_id_is_404(client):
    assert client.get("/repos/" + "0" * 32).status_code == 404
    assert client.get("/repos/..").status_code == 404


# POST /search. The database connection and embedder are replaced through
# FastAPI's dependency overrides, so these tests make no cloud calls.

SEARCH_ROW = {
    "score": 0.0328, "vector_rank": 1, "keyword_rank": 1, "distance": 0.2,
    "content": "Section: Changelog > [3.34.0](...) (2026-10-17) > Features\n\n* add things",
    "repo_id": "upstream-monitor", "source_type": "external",
    "source_uri": "https://raw.githubusercontent.com/openai/openai-python/3eb0837/CHANGELOG.md",
    "metadata": {"title": "openai/openai-python: CHANGELOG.md (v3.34.0, 2026-10-17)",
                 "provider": "openai", "commit_sha": "3eb0837", "sdk_version": "3.34.0"},
}


class FakeSearchConnection:
    """Returns canned rows, records statements and whether it was closed."""

    def __init__(self, rows=(SEARCH_ROW,)):
        self.rows, self.calls, self.closed = list(rows), [], False

    def cursor(self, row_factory=None):
        connection = self

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params):
                connection.calls.append(params)
                return self

            def fetchall(self):
                return connection.rows

        return Cursor()

    def close(self):
        self.closed = True


@pytest.fixture
def search_api():
    """A client whose /search uses a fake connection and embedder."""
    connection = FakeSearchConnection()

    def fake_connection():
        try:
            yield connection
        finally:
            connection.close()

    app.dependency_overrides[get_search_connection] = fake_connection
    app.dependency_overrides[get_embedder] = lambda: (lambda text: [0.1] * config.EMBEDDING_DIMENSIONS)
    yield TestClient(app), connection
    app.dependency_overrides.clear()


def test_search_returns_results_with_citations_and_applies_defaults(search_api):
    client, connection = search_api
    response = client.post("/search", json={"query": "openai 3.34.0 features", "provider": "openai"})
    assert response.status_code == 200
    body = response.json()
    assert body["query"] == "openai 3.34.0 features"
    (result,) = body["results"]
    assert result["rank"] == 1 and result["commit_sha"] == "3eb0837" and result["sdk_version"] == "3.34.0"
    assert result["content"].startswith("Section: Changelog > [3.34.0]")
    (params,) = connection.calls
    assert params["source_type"] == "external" and params["limit"] == retrieval.DEFAULT_LIMIT
    assert params["provider"] == "openai"
    assert connection.closed


@pytest.mark.parametrize("body", [
    {"query": ""},
    {"query": "   "},
    {"query": "x", "limit": retrieval.MAX_LIMIT + 1},
    {"query": "x", "limit": 0},
    {"query": "x", "source_type": "public"},
    {"provider": "openai"},
])
def test_search_rejects_invalid_requests(search_api, body):
    client, connection = search_api
    assert client.post("/search", json=body).status_code == 422
    assert connection.calls == []


def test_search_reports_unavailable_database(monkeypatch):
    def refuse():
        raise psycopg.OperationalError("connection refused at 10.0.0.5")

    monkeypatch.setattr(retrieval, "connect", refuse)
    app.dependency_overrides[get_embedder] = lambda: (lambda text: [0.1] * config.EMBEDDING_DIMENSIONS)
    try:
        response = TestClient(app).post("/search", json={"query": "stripe customers"})
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 503
    assert response.json() == {"detail": "documentation database unavailable"}  # no internal details


def test_search_reports_unavailable_embedding(search_api):
    client, connection = search_api

    def expired_login(text):
        raise RuntimeError("invalid_grant")

    app.dependency_overrides[get_embedder] = lambda: expired_login
    response = client.post("/search", json={"query": "stripe customers"})
    assert response.status_code == 503
    assert response.json() == {"detail": "query embedding unavailable"}
    assert connection.calls == [] and connection.closed


def test_search_exposes_exact_snapshot_package_and_cosine_gate(search_api):
    client, connection = search_api
    params = {"package_name": "openai", "ecosystem": "pypi", "sdk_version": "3.34.0", "min_similarity": 0.61}
    assert client.post("/search", json={"query": "image generation", **params}).status_code == 200
    sql, = connection.calls
    assert sql["package"].obj == [{"name": "openai", "ecosystem": "pypi"}]
    assert sql["sdk_version"] == "3.34.0" and sql["min_similarity"] == 0.61
    assert client.post("/search", json={"query": "x", "package_name": "openai"}).status_code == 422
