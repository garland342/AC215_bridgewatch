"""Vertex task entrypoints: restore pinned inputs, ingest, then evaluate.

Each task receives GCS artifact URIs. No local filesystem is shared between
Vertex workers. Credentials come from the worker identity and Secret Manager.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[2]
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SECRET_VERSION = re.compile(r"^projects/[^/]+/secrets/[^/]+/versions/[0-9]+$")
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_FILES = 10000


def sha256_file(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def safe_relative(value: str) -> PurePosixPath:
    path = PurePosixPath(value)
    if not value or "\\" in value or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"Unsafe archive/dataset path: {value!r}")
    return path


def safe_extract(archive: Path, destination: Path) -> None:
    """Extract regular files only, with bounded size and no links/traversal."""
    destination.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getmembers()
        if len(members) > MAX_ARCHIVE_FILES:
            raise ValueError("Dataset archive contains too many entries")
        total = 0
        names: set[str] = set()
        for member in members:
            relative = safe_relative(member.name)
            if member.name in names:
                raise ValueError(f"Duplicate archive member: {member.name}")
            names.add(member.name)
            if not (member.isfile() or member.isdir()):
                raise ValueError(f"Only regular files/directories are accepted: {member.name}")
            total += member.size
            if total > MAX_ARCHIVE_BYTES or member.size < 0:
                raise ValueError("Dataset archive exceeds its uncompressed size limit")
            target = destination.joinpath(*relative.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(member) as source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)


def validate_dataset(dataset: Path) -> None:
    manifest_path = dataset / "corpus" / "manifest.json"
    sources = json.loads(manifest_path.read_text())
    if not isinstance(sources, list) or not sources:
        raise ValueError("Corpus manifest must be a non-empty source list")
    for source in sources:
        relative = safe_relative(source["snapshot_path"])
        expected = source["sha256"]
        if not SHA256.fullmatch(expected):
            raise ValueError("Invalid corpus SHA-256")
        snapshot = manifest_path.parent.joinpath(*relative.parts)
        if snapshot.is_symlink() or not snapshot.is_file() or sha256_file(snapshot) != expected:
            raise ValueError(f"Snapshot checksum mismatch: {source['snapshot_path']}")
    queries = dataset / "queries.jsonl"
    if not queries.is_file() or not queries.read_text().strip():
        raise ValueError("Dataset requires non-empty queries.jsonl")
    from bridgewatch_rag.evaluation import load_dataset

    load_dataset(dataset, "all")


def parse_gcs_uri(uri: str) -> tuple[str, str]:
    parsed = urlparse(uri)
    if parsed.scheme != "gs" or not parsed.netloc or not parsed.path.lstrip("/") or parsed.query or parsed.fragment:
        raise ValueError("Expected gs://bucket/object URI")
    return parsed.netloc, parsed.path.lstrip("/")


def download(uri: str, destination: Path) -> None:
    from google.cloud import storage

    bucket, key = parse_gcs_uri(uri)
    blob = storage.Client().bucket(bucket).blob(key)
    blob.reload()
    if blob.size is not None and blob.size > MAX_ARCHIVE_BYTES:
        raise ValueError("Artifact exceeds the download size limit")
    blob.download_to_filename(str(destination))


def upload(path: Path, uri: str, *, content_type: str = "application/octet-stream") -> None:
    from google.cloud import storage

    bucket, key = parse_gcs_uri(uri)
    storage.Client().bucket(bucket).blob(key).upload_from_filename(str(path), content_type=content_type)


def restore_dataset(uri: str, expected_sha256: str, work: Path) -> tuple[Path, Path]:
    if not SHA256.fullmatch(expected_sha256):
        raise ValueError("Expected a full SHA-256 for the pinned dataset")
    archive = work / "dataset.tar.gz"
    download(uri, archive)
    if sha256_file(archive) != expected_sha256:
        raise ValueError("Dataset archive checksum mismatch")
    dataset = work / "dataset"
    safe_extract(archive, dataset)
    validate_dataset(dataset)
    return archive, dataset


def read_secret(resource: str) -> str:
    if not SECRET_VERSION.fullmatch(resource):
        raise ValueError("Use a numbered Secret Manager version resource, never a literal password")
    from google.cloud import secretmanager

    result = secretmanager.SecretManagerServiceClient().access_secret_version(request={"name": resource})
    return result.payload.data.decode("utf-8")


@contextlib.contextmanager
def database_environment(args):
    """Run the proxy in this cloud worker, using its attached ADC identity."""
    password = read_secret(args.db_password_secret)
    env = {
        **os.environ,
        "GCP_PROJECT": args.project,
        "GCP_REGION": args.region,
        "DOCS_BUCKET": args.docs_bucket,
        "TENANT_ID": args.tenant,
        "SOURCE_COMMIT": args.source_commit,
        "PGHOST": "127.0.0.1",
        "PGPORT": str(args.proxy_port),
        "PGDATABASE": args.db_name,
        "PGUSER": args.db_user,
        "PGPASSWORD": password,
        "SEARCH_COLLECTIONS": args.collection,
    }
    proxy = subprocess.Popen([
        args.proxy_binary, "--address", "127.0.0.1", "--port", str(args.proxy_port),
        args.sql_connection_name,
    ])
    try:
        deadline = time.monotonic() + 45
        while True:
            if proxy.poll() is not None:
                raise RuntimeError(f"Cloud SQL proxy exited with code {proxy.returncode}")
            try:
                with socket.create_connection(("127.0.0.1", args.proxy_port), timeout=1):
                    break
            except OSError:
                if time.monotonic() > deadline:
                    raise RuntimeError("Cloud SQL proxy did not become ready") from None
                time.sleep(0.2)
        yield env
    finally:
        proxy.terminate()
        try:
            proxy.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proxy.kill()
            proxy.wait()


def run_command(arguments: list[str], env: dict[str, str]) -> None:
    subprocess.run(arguments, cwd=ROOT, env=env, check=True)


def pack_directory(directory: Path, archive: Path) -> None:
    """Create a portable bundle without symlinks, caches, credentials or Git."""
    with archive.open("wb") as target, gzip.GzipFile(filename="", mode="wb", fileobj=target, mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w") as bundle:
            for path in sorted(directory.rglob("*")):
                relative = path.relative_to(directory)
                if any(part in {".git", ".env", "__pycache__", ".dvc", ".venv"} for part in relative.parts):
                    continue
                if path.is_symlink():
                    raise ValueError(f"Symlinks are not supported: {relative}")
                if path.is_file():
                    info = tarfile.TarInfo(relative.as_posix())
                    info.size = path.stat().st_size
                    info.mode = 0o644
                    with path.open("rb") as stream:
                        bundle.addfile(info, stream)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=("materialize", "ingest", "evaluate"))
    parser.add_argument("--dataset-uri", required=True)
    parser.add_argument("--dataset-sha256", required=True)
    parser.add_argument("--output-uri", required=True)
    parser.add_argument("--state-uri")
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--collection", required=True)
    parser.add_argument("--source-commit", required=True)
    parser.add_argument("--project")
    parser.add_argument("--region", default="us-east1")
    parser.add_argument("--docs-bucket")
    parser.add_argument("--tenant", default="local-demo")
    parser.add_argument("--sql-connection-name")
    parser.add_argument("--db-name", default="bridgewatch")
    parser.add_argument("--db-user", default="postgres")
    parser.add_argument("--db-password-secret")
    parser.add_argument("--proxy-binary", default="/usr/local/bin/cloud-sql-proxy")
    parser.add_argument("--proxy-port", type=int, default=5432)
    parser.add_argument("--split", choices=("dev", "test", "all"), default="test")
    parser.add_argument("--modes", default="vector,hybrid")
    parser.add_argument("--params", default="params.yaml")
    args = parser.parse_args(argv)
    if args.stage != "materialize":
        for name in ("project", "docs_bucket", "sql_connection_name", "db_password_secret"):
            if not getattr(args, name):
                parser.error(f"{args.stage} requires --{name.replace('_', '-')}")
    with tempfile.TemporaryDirectory(prefix="bridgewatch-eval-") as temporary:
        work = Path(temporary)
        archive, dataset = restore_dataset(args.dataset_uri, args.dataset_sha256, work)
        if args.stage == "materialize":
            upload(archive, args.output_uri, content_type="application/gzip")
        elif args.stage == "ingest":
            with database_environment(args) as env:
                run_command([sys.executable, "rag/scripts/init_db.py"], env)
                run_command([
                    sys.executable, "rag/scripts/ingest.py", "--manifest",
                    str(dataset / "corpus/manifest.json"), "--repo-id", args.collection,
                ], env)
            state = work / "state.json"
            state.write_text(json.dumps({
                "success": True, "collection": args.collection, "run_id": args.run_id,
                "dataset_sha256": args.dataset_sha256, "source_commit": args.source_commit,
            }, indent=2) + "\n")
            upload(state, args.output_uri, content_type="application/json")
        else:
            if not args.state_uri:
                parser.error("evaluate requires --state-uri from the ingestion task")
            state_file = work / "state.json"
            download(args.state_uri, state_file)
            state = json.loads(state_file.read_text())
            expected = {"success": True, "collection": args.collection, "run_id": args.run_id,
                        "dataset_sha256": args.dataset_sha256, "source_commit": args.source_commit}
            if state != expected:
                raise ValueError("Ingestion artifact does not match this evaluation run")
            output = work / "results"
            try:
                with database_environment(args) as env:
                    run_command([
                        sys.executable, "rag/scripts/evaluate.py", "--dataset", str(dataset),
                        "--output", str(output), "--split", args.split,
                        "--modes", *args.modes.split(","), "--collection", args.collection,
                        "--run-id", args.run_id, "--params", args.params,
                    ], env)
                if not json.loads((output / "run.json").read_text()).get("success"):
                    raise RuntimeError("Evaluation command did not produce a successful run report")
            except Exception as error:
                output.mkdir(parents=True, exist_ok=True)
                if not (output / "run.json").exists():
                    (output / "run.json").write_text(json.dumps({
                        "run_id": args.run_id, "success": False,
                        "error": f"{type(error).__name__}: evaluation task failed; inspect Cloud Logging",
                    }) + "\n")
                raise
            finally:
                # Preserve real failure reports even when the task exits nonzero.
                if output.exists():
                    shutil.copy2(state_file, output / "managed-ingestion.json")
                    results = work / "results.tar.gz"
                    pack_directory(output, results)
                    upload(results, args.output_uri, content_type="application/gzip")
    print(json.dumps({"stage": args.stage, "success": True, "output_uri": args.output_uri}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
