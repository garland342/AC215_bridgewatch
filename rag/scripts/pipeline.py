"""One-command RAG run with streaming logs and versioned evidence artifacts."""
import argparse
import hashlib
import importlib.metadata
import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import psycopg

from common import DIMENSIONS, MODEL, PROJECT, REGION, REPO, ROOT, TENANT, connect, log, source_commit
from ingest import CHUNKER_VERSION


def code_fingerprint():
    """Identify actual source files, including changes not yet committed to Git."""
    paths = []
    for folder in ("scripts", "src", "sql"):
        paths.extend(p for p in (ROOT / "rag" / folder).rglob("*") if p.suffix in {".py", ".sql"})
    paths.extend(ROOT / path for path in (
        "rag/pyproject.toml", "rag/uv.lock", "rag/Dockerfile.pipeline", "compose.rag.yaml",
    ))
    digest = hashlib.sha256()
    for path in sorted(paths):
        if path.is_file():
            digest.update(str(path.relative_to(ROOT)).encode())
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return digest.hexdigest()


def wait_for_database(timeout=45):
    """Wait for an authenticated SQL connection, before pgvector initialization."""
    deadline = time.monotonic() + timeout
    while True:
        try:
            with psycopg.connect("", connect_timeout=3) as connection:
                connection.execute("SELECT 1")
            return
        except psycopg.OperationalError:
            if time.monotonic() >= deadline:
                raise
            log("Waiting for the Cloud SQL proxy/database")
            time.sleep(2)


def run_step(name, arguments, artifacts):
    """Stream combined output to the terminal and a log, retaining failure codes."""
    started = time.monotonic()
    command = [sys.executable, "-u", *arguments]
    log(f"Starting {name}")
    with (artifacts / f"{name}.log").open("w", encoding="utf-8") as output:
        process = subprocess.Popen(
            command, cwd=ROOT / "rag", stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, text=True, bufsize=1,
        )
        try:
            for line in process.stdout:
                print(line, end="", flush=True)
                output.write(line)
                output.flush()
            returncode = process.wait()
        except BaseException:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            raise
        finally:
            process.stdout.close()
    return {
        "name": name, "command": ["python", *arguments],
        "seconds": round(time.monotonic() - started, 3),
        "returncode": returncode, "log": f"{name}.log",
    }


def write_report(report, artifacts):
    (artifacts / "run.json").write_text(
        json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--artifact-dir", type=Path, help="A new directory for this run's logs/report")
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    artifacts = args.artifact_dir or ROOT / "rag/artifacts/runs" / now.strftime("%Y%m%dT%H%M%S.%fZ")
    artifacts.mkdir(parents=True, exist_ok=False)
    report = {
        "started_at": now.isoformat(), "success": False, "steps": [],
        "source_commit": source_commit(), "code_sha256": code_fingerprint(),
        "embedding_model": MODEL, "embedding_dimensions": DIMENSIONS,
        "gcp_project": PROJECT, "embedding_region": REGION,
        "chunker_version": CHUNKER_VERSION, "tenant_id": TENANT, "repo_id": REPO,
        "manifest_sha256": hashlib.sha256((ROOT / "docs/sources.json").read_bytes()).hexdigest(),
        "packages": {name: importlib.metadata.version(name) for name in (
            "google-genai", "psycopg", "pgvector", "tiktoken",
        )},
    }
    started = time.monotonic()
    try:
        wait_for_database()
        steps = [
            ("01-init", ["scripts/init_db.py"]),
            ("02-ingest", ["scripts/ingest.py"]),
            ("03-cached-ingest", ["scripts/ingest.py"]),
            ("04-external-retrieval", ["scripts/search.py", "What parameters can I provide when creating a Stripe customer?", "--source", "external"]),
            ("05-internal-retrieval", ["scripts/search.py", "Where are uploaded repositories stored?", "--source", "internal"]),
            ("06-verify", ["scripts/verify.py"]),
        ]
        for name, arguments in steps:
            result = run_step(name, arguments, artifacts)
            report["steps"].append(result)
            write_report(report, artifacts)
            if result["returncode"]:
                raise RuntimeError(f"{name} failed with exit code {result['returncode']}; see its log")

        with connect() as connection:
            report["documents"] = connection.execute(
                """SELECT id, source_uri, raw_uri, source_type, metadata
                FROM documents WHERE tenant_id = %s AND repo_id = %s AND is_current
                ORDER BY source_uri""", (TENANT, REPO),
            ).fetchall()
            report["database"] = {
                "postgresql": connection.execute("SHOW server_version").fetchone()["server_version"],
                "pgvector": connection.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()["extversion"],
            }
        report["success"] = True
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        report["seconds"] = round(time.monotonic() - started, 3)
        write_report(report, artifacts)
        log(f"Run evidence: {artifacts}")
    log(f"Pipeline passed in {report['seconds']:.2f}s")


if __name__ == "__main__":
    main()
