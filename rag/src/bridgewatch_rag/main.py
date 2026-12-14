import logging
import os
import re
import shutil
import socket
import uuid
from collections.abc import Iterator
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import psycopg
from fastapi import Depends, FastAPI, File, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, Field

from bridgewatch_rag import config, dependencies, local_models, retrieval
from bridgewatch_rag.observability import deployment_metadata, log_request
from bridgewatch_rag.repositories import read_repository, read_review
from bridgewatch_rag.security_reports import read_reports
from bridgewatch_rag.subscriptions import read_subscriptions

app = FastAPI(title="Bridgewatch RAG")
app.middleware("http")(log_request)
logger = logging.getLogger(__name__)

REPO_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
# Cap the file listing so a huge repository does not produce a huge response.
MAX_LISTED_FILES = 1000


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "rag"}


@app.get("/security/reports")
def security_reports(response: Response) -> dict:
    """Display reports for all scanned repositories, including CLI scan IDs."""
    response.headers["Cache-Control"] = "no-store"
    return read_reports()


@app.get("/security/reports/{repo_id}")
def security_report(repo_id: str, response: Response) -> dict:
    """Use the repository ID from an upload or a --repo ID=PATH scan."""
    response.headers["Cache-Control"] = "no-store"
    return read_reports(repo_id)


@app.get("/subscriptions")
def subscriptions(response: Response) -> dict:
    """Repositories subscribed to upstream changes, with their latest reported issues."""
    response.headers["Cache-Control"] = "no-store"
    return read_subscriptions()


@app.get("/repositories/{owner}/{name}")
def repository(owner: str, name: str, response: Response) -> dict:
    """One connected repository: its packages (pinned, latest, status) and its reviews."""
    response.headers["Cache-Control"] = "no-store"
    return read_repository(owner, name)


@app.get("/repositories/{owner}/{name}/reviews/{review_id}")
def repository_review(owner: str, name: str, review_id: str, response: Response) -> dict:
    """One review in full: the agent's report and the proposed change."""
    response.headers["Cache-Control"] = "no-store"
    return read_review(owner, name, review_id)


@app.get("/version")
def version() -> dict[str, str | int]:
    """Identify the deployed code and corpus without returning credentials."""
    return {
        **deployment_metadata(),
        "embedding_model": config.EMBEDDING_MODEL,
        "retrieval_mode": config.RETRIEVAL_MODE,
        "retrieval_candidates": config.RETRIEVAL_CANDIDATES,
        "retrieval_rrf_k": config.RETRIEVAL_RRF_K,
    }


def require_repository_storage() -> None:
    if os.getenv("UPLOADS_ENABLED", "true").lower() not in {"true", "1", "yes"}:
        raise HTTPException(503, "repository storage is not enabled on this deployment")


@app.post("/repos")
def upload_repo(file: UploadFile = File(...)) -> dict[str, str | int]:
    """Accept a zipped repository and unpack it for dependency extraction."""
    require_repository_storage()
    repo_id = uuid.uuid4().hex
    repo_dir = config.REPO_STORAGE_DIR / repo_id
    repo_dir.mkdir(parents=True, exist_ok=True)

    # Keep only the base name so a client-supplied filename cannot escape repo_dir.
    archive_path = repo_dir / Path(file.filename or "repo.zip").name
    with archive_path.open("wb") as out:
        shutil.copyfileobj(file.file, out)
    try:
        shutil.unpack_archive(archive_path, repo_dir / "src")
    except (shutil.ReadError, ValueError, OSError) as error:
        shutil.rmtree(repo_dir, ignore_errors=True)
        # The underlying error names the server's storage path; keep it in the log.
        logger.warning("Could not unpack upload %s: %s", archive_path.name, error)
        raise HTTPException(400, f"{archive_path.name} is not a .zip or tar archive.") from error

    return {"repo_id": repo_id, "archive": archive_path.name, "file_count": len(_source_files(repo_dir))}


@app.get("/repos")
def list_repos() -> dict:
    """List uploaded repositories as they exist on this container's storage volume."""
    require_repository_storage()
    repos = []
    if config.REPO_STORAGE_DIR.is_dir():
        for repo_dir in config.REPO_STORAGE_DIR.iterdir():
            if repo_dir.is_dir() and REPO_ID_PATTERN.match(repo_dir.name):
                repos.append(_summary(repo_dir))
    repos.sort(key=lambda repo: repo["uploaded_at"], reverse=True)
    return {"container": socket.gethostname(), "storage_dir": str(config.REPO_STORAGE_DIR), "repos": repos}


@app.get("/repos/{repo_id}")
def get_repo(repo_id: str) -> dict:
    """Return one repository's summary and the extracted files found on disk."""
    require_repository_storage()
    repo_dir = _repo_dir(repo_id)
    files = _source_files(repo_dir)
    src_dir = repo_dir / "src"
    return {
        **_summary(repo_dir),
        "container": socket.gethostname(),
        "files": [
            {"path": path.relative_to(src_dir).as_posix(), "size": path.stat().st_size}
            for path in files[:MAX_LISTED_FILES]
        ],
        "truncated": len(files) > MAX_LISTED_FILES,
    }


def get_versions_connection() -> Iterator[psycopg.Connection | None]:
    """Like ``get_search_connection``, but ``None`` instead of a 503 when the
    database is down: dependency extraction still works without it."""
    try:
        connection = retrieval.connect()
    except psycopg.Error as error:
        logger.warning("Version lookup database connection failed: %s", error)
        yield None
        return
    try:
        yield connection
    finally:
        connection.close()


@app.get("/repos/{repo_id}/dependencies")
def get_dependencies(
    repo_id: str, connection: psycopg.Connection | None = Depends(get_versions_connection)
) -> dict:
    """Extract a repository's dependencies and generate one search query for each.

    Step one of the dashboard's pipeline; each query is then sent to
    ``POST /search``. Latest versions come from the documents the upstream
    monitor ingested (``versions_from``). If the database cannot be reached,
    the dependencies are still returned, without latest versions, and
    ``versions_error`` says why.
    """
    repo_dir = _repo_dir(repo_id)
    latest, error = None, None
    if connection is None:
        error = "documentation database unavailable"
    else:
        try:
            latest = dependencies.ingested_latest_versions(
                connection, tenant=config.TENANT_ID, collections=[config.MONITOR_COLLECTION]
            )
        except psycopg.Error:
            logger.exception("Latest version lookup failed")
            error = "documentation database unavailable"
    found = dependencies.extract_dependencies(repo_dir / "src", latest_versions=latest)
    return {
        "repo_id": repo_id,
        "versions_from": config.MONITOR_COLLECTION,
        "versions_error": error,
        "dependencies": [asdict(dependency) for dependency in found],
    }


class SearchRequest(BaseModel):
    """Body of ``POST /search``. FastAPI rejects invalid bodies with a 422.

    The document collections searched are deliberately not a field: they come from
    server configuration (``SEARCH_COLLECTIONS``), so callers such as the agent
    never need to know internal collection names.
    """

    query: str = Field(min_length=1, max_length=retrieval.MAX_QUERY_CHARS)
    provider: str | None = None
    sdk_version: str | None = Field(default=None, min_length=1)
    api_version: str | None = Field(default=None, min_length=1)
    commit_sha: str | None = Field(default=None, min_length=1)
    package_name: str | None = Field(default=None, min_length=1)
    ecosystem: Literal["pypi", "npm"] | None = None
    min_similarity: float | None = Field(default=config.RETRIEVAL_MIN_SIMILARITY, ge=-1, le=1)
    source_type: Literal["external", "internal"] | None = "external"
    limit: int = Field(default=retrieval.DEFAULT_LIMIT, ge=1, le=retrieval.MAX_LIMIT)


class SearchResponse(BaseModel):
    query: str
    results: list[retrieval.SearchResult]


class _EmbeddingFailed(Exception):
    """Marks a failure inside the embedder, so it is reported as such."""


def get_search_connection() -> Iterator[psycopg.Connection]:
    """Provide a read-only database connection for one request, then close it.

    Used through ``Depends`` so tests can replace it. A connection per request
    is simple and survives proxy restarts; the handshake costs little next to
    embedding the query.
    """
    try:
        connection = retrieval.connect()
    except psycopg.Error as error:
        logger.warning("Search database connection failed: %s", error)
        raise HTTPException(503, "documentation database unavailable") from error
    try:
        yield connection
    finally:
        connection.close()


def get_embedder() -> retrieval.Embedder:
    """Provide the query embedder (Vertex AI); replaced by a fake in tests."""
    return retrieval.embed_query


@app.post("/search")
def search_docs(
    request: SearchRequest,
    http_request: Request,
    connection: psycopg.Connection = Depends(get_search_connection),
    embed: retrieval.Embedder = Depends(get_embedder),
) -> SearchResponse:
    """Hybrid (vector + keyword) search over the ingested documentation.

    Returns the most relevant chunks, best first, each with the citation
    fields needed to point at its source (see ``retrieval.SearchResult``).
    A plain ``def``: the database and Vertex AI clients block, so FastAPI runs
    this in a worker thread and other requests are not held up.

    Error details are logged here but not returned, so callers never see
    internal hostnames or credentials problems.
    """

    def guarded_embed(text: str):
        try:
            return embed(text)
        except Exception as error:
            raise _EmbeddingFailed from error

    try:
        results = retrieval.search(
            request.query,
            connection=connection,
            embed=guarded_embed,
            provider=request.provider, sdk_version=request.sdk_version, api_version=request.api_version,
            commit_sha=request.commit_sha, package_name=request.package_name, ecosystem=request.ecosystem,
            min_similarity=request.min_similarity,
            allow_scoped_phrase="min_similarity" not in request.model_fields_set,
            source_type=request.source_type,
            limit=max(min(15, config.RETRIEVAL_CANDIDATES), request.limit) if config.RERANK_ENABLED else request.limit,
        )
        if config.RERANK_ENABLED:
            results = local_models.rerank(request.query, results, request.limit)
    except ValueError as error:
        # Input Pydantic cannot catch, such as a query of only spaces.
        raise HTTPException(422, str(error)) from error
    except _EmbeddingFailed as error:
        logger.exception("Query embedding failed")
        raise HTTPException(503, "query embedding unavailable") from error
    except psycopg.Error as error:
        logger.exception("Search query failed")
        raise HTTPException(503, "documentation database unavailable") from error
    http_request.state.result_count = len(results)
    return SearchResponse(query=request.query, results=results)


def _repo_dir(repo_id: str) -> Path:
    if not REPO_ID_PATTERN.match(repo_id):
        raise HTTPException(404, "Repository not found")
    repo_dir = config.REPO_STORAGE_DIR / repo_id
    if not repo_dir.is_dir():
        raise HTTPException(404, "Repository not found")
    return repo_dir


def _source_files(repo_dir: Path) -> list[Path]:
    src_dir = repo_dir / "src"
    if not src_dir.is_dir():
        return []
    return sorted(path for path in src_dir.rglob("*") if path.is_file())


def _summary(repo_dir: Path) -> dict:
    archives = [path for path in repo_dir.iterdir() if path.is_file()]
    files = _source_files(repo_dir)
    return {
        "repo_id": repo_dir.name,
        "archive": archives[0].name if archives else None,
        "path": str(repo_dir),
        "uploaded_at": datetime.fromtimestamp(repo_dir.stat().st_mtime, UTC).isoformat(),
        "file_count": len(files),
        "total_bytes": sum(path.stat().st_size for path in files),
    }
