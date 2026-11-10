import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from bridgewatch_rag import observability
from bridgewatch_rag.main import app


@pytest.fixture
def logged_client(monkeypatch):
    records = []
    monkeypatch.setattr(observability, "emit_request", records.append)
    monkeypatch.setenv("SOURCE_COMMIT", "a" * 40)
    monkeypatch.setenv("CORPUS_VERSION", "frozen-v1")
    return TestClient(app), records


def test_health_logs_metadata_and_preserves_request_id(logged_client):
    client, records = logged_client
    response = client.get("/health?password=do-not-log", headers={
        "X-Request-ID": "demo-123", "Authorization": "Bearer do-not-log",
    })
    assert response.status_code == 200
    assert response.headers["x-request-id"] == "demo-123"
    assert response.headers["x-corpus-version"] == "frozen-v1"
    assert records[0]["request_id"] == "demo-123"
    assert records[0]["route"] == "/health"
    assert records[0]["elapsed_ms"] >= 0
    assert records[0]["source_commit"] == "a" * 40
    assert "do-not-log" not in json.dumps(records)


def test_untrusted_request_id_is_replaced(logged_client):
    client, records = logged_client
    response = client.get("/health", headers={"X-Request-ID": "x" * 129})
    assert len(response.headers["x-request-id"]) == 32
    assert records[0]["request_id"] == response.headers["x-request-id"]


def test_logging_uses_route_template(logged_client, monkeypatch, tmp_path):
    from bridgewatch_rag import config
    monkeypatch.setattr(config, "REPO_STORAGE_DIR", tmp_path)
    client, records = logged_client
    assert client.get("/repos/" + "0" * 32).status_code == 404
    assert records[0]["route"] == "/repos/{repo_id}"
    assert records[0]["severity"] == "WARNING"


def test_trace_correlates_with_google_request(logged_client, monkeypatch):
    client, records = logged_client
    monkeypatch.setenv("GCP_PROJECT", "test-project")
    client.get("/health", headers={"X-Cloud-Trace-Context": "a" * 32 + "/123;o=1"})
    assert records[0]["logging.googleapis.com/trace"] == "projects/test-project/traces/" + "a" * 32


def test_version_does_not_return_secrets(logged_client, monkeypatch):
    client, _ = logged_client
    monkeypatch.setenv("PGPASSWORD", "do-not-return")
    body = client.get("/version").json()
    assert body["corpus_version"] == "frozen-v1"
    assert "do-not-return" not in json.dumps(body)


def test_cloud_search_deployment_rejects_ephemeral_uploads(logged_client, monkeypatch, tmp_path):
    from bridgewatch_rag import config
    monkeypatch.setenv("UPLOADS_ENABLED", "false")
    monkeypatch.setattr(config, "REPO_STORAGE_DIR", tmp_path)
    client, records = logged_client
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("app.py", "print(1)")
    assert client.post("/repos", files={"file": ("app.zip", buf.getvalue())}).status_code == 503
    assert client.get("/repos").status_code == 503
    assert client.get("/repos/" + "0" * 32).status_code == 503
    assert not list(tmp_path.iterdir())
    assert all(r["status"] == 503 for r in records)


def test_unhandled_failure_logs_route_and_status_without_request_data(monkeypatch):
    from fastapi import FastAPI

    records = []
    monkeypatch.setattr(observability, "emit_request", records.append)
    isolated = FastAPI()
    isolated.middleware("http")(observability.log_request)

    @isolated.post("/fail/{private_path}")
    def fail(private_path: str):
        raise RuntimeError("private-exception-value")

    with TestClient(isolated, raise_server_exceptions=False) as client:
        response = client.post("/fail/private-path-value?secret=private-query-value",
                               json={"secret": "private-body-value"},
                               headers={"Authorization": "Bearer private-token-value"})
    assert response.status_code == 500
    assert records[0]["route"] == "/fail/{private_path}"
    assert records[0]["status"] == 500
    assert records[0]["severity"] == "ERROR"
    assert "private-" not in json.dumps(records)
