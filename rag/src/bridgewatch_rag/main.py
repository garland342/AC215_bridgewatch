import re
import shutil
import socket
import uuid
from datetime import UTC, datetime
from pathlib import Path

from fastapi import FastAPI, File, HTTPException, Response, UploadFile

from bridgewatch_rag import config
from bridgewatch_rag.security_reports import read_reports

app = FastAPI(title="Bridgewatch RAG")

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


@app.post("/repos")
def upload_repo(file: UploadFile = File(...)) -> dict[str, str | int]:
    """Accept a zipped repository and unpack it for dependency extraction."""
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
        raise HTTPException(400, f"Could not unpack {archive_path.name}: {error}") from error

    # TODO: extract dependencies, retrieve relevant documentation, run LLM upgrade analysis
    return {"repo_id": repo_id, "archive": archive_path.name, "file_count": len(_source_files(repo_dir))}


@app.get("/repos")
def list_repos() -> dict:
    """List uploaded repositories as they exist on this container's storage volume."""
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
