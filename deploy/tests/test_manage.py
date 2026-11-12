from argparse import Namespace
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from deploy import manage


def test_deployment_is_authenticated_and_uses_secret_reference():
    args = Namespace(project="p", region="us-east1", service="rag", image_uri="registry/image@sha256:" + "a"*64,
                     source_commit="abc", service_account=None, sql_connection_name="p:r:i", collection="eval",
                     dataset_sha256="b"*64, corpus_sha256="c"*64, db_password_secret="password:1", db_name="db", db_user="readonly",
                     tenant="test", mode="hybrid", embedding_model="embedding", candidates=50, rrf_k=60)
    command = manage.deploy_command(args)
    assert "--no-allow-unauthenticated" in command
    assert "--allow-unauthenticated" not in command
    assert command[command.index("--set-secrets") + 1] == "PGPASSWORD=password:1"
    assert command[command.index("--port") + 1] == "8000"
    settings = command[command.index("--set-env-vars") + 1]
    assert "UPLOADS_ENABLED=false" in settings
    assert "PGHOST=/cloudsql/p:r:i" in settings
    assert "CORPUS_VERSION=" + "c"*64 in settings


def test_preflight_reports_suspended_sql_as_failure(tmp_path, monkeypatch):
    def response(arguments):
        if arguments[0] == "billing":
            return {"billingEnabled": True}
        if arguments[0] == "sql":
            return {"state": "SUSPENDED", "suspensionReason": ["BILLING_ISSUE"]}
        return [{"config": {"name": name}} for name in manage.APIS]
    monkeypatch.setattr(manage, "gcloud_json", response)
    output = tmp_path / "preflight.json"
    assert manage.preflight(Namespace(project="p", sql_instance="sql", output=output)) == 1
    report = json.loads(output.read_text())
    assert report["success"] is False
    assert report["checks"]["sql"]["state"] == "SUSPENDED"


def test_deploy_dry_run_never_calls_subprocess(monkeypatch, capsys):
    monkeypatch.setattr(manage.subprocess, "run", lambda *a, **k: (_ for _ in ()).throw(AssertionError("mutation")))
    assert manage.main(["deploy", "--project", "p", "--image-uri", "registry/image@sha256:" + "a"*64,
                        "--source-commit", "abc", "--sql-connection-name", "p:r:i", "--collection", "eval",
                        "--dataset-sha256", "b"*64, "--corpus-sha256", "c"*64,
                        "--db-password-secret", "password:1", "--dry-run"]) == 0
    assert json.loads(capsys.readouterr().out)["dry_run"] is True


def test_smoke_network_failure_saves_failure_without_token(tmp_path, monkeypatch):
    from urllib.error import URLError
    monkeypatch.setattr(manage, "run", lambda *a, **k: "sensitive-token")
    monkeypatch.setattr(manage, "urlopen", lambda *a, **k: (_ for _ in ()).throw(URLError("unreachable")))
    output = tmp_path / "response.json"
    assert manage.main(["smoke", "--url", "https://example.run.app", "--output", str(output)]) == 1
    assert json.loads(output.read_text())["success"] is False
    assert "sensitive-token" not in output.read_text()


def test_smoke_rejects_healthy_but_stale_deployment(tmp_path, monkeypatch):
    import io
    monkeypatch.setattr(manage, "run", lambda *a, **k: "sensitive-token")
    responses = [
        {"results": [{"source_uri": "https://example/doc", "content": "real passage"}]},
        {"corpus_version": "old", "source_commit": "abc", "retrieval_mode": "hybrid"},
    ]
    def response(*args, **kwargs):
        stream = io.BytesIO(json.dumps(responses.pop(0)).encode())
        stream.status = 200
        stream.headers = {"X-Request-ID": "request-123", "Content-Type": "application/json"}
        return stream
    monkeypatch.setattr(manage, "urlopen", response)
    output = tmp_path / "response.json"
    assert manage.main(["smoke", "--url", "https://example.run.app", "--output", str(output),
                        "--expected-corpus-sha256", "new"]) == 1
    assert "corpus_version" in json.loads(output.read_text())["error"]
    assert "sensitive-token" not in output.read_text()
