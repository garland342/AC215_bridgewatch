import shutil
import uuid

from fastapi import FastAPI, File, UploadFile

from bridgewatch_rag import config

app = FastAPI(title="Bridgewatch RAG")


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "rag"}


@app.post("/repos")
def upload_repo(file: UploadFile = File(...)) -> dict[str, str]:
    """Accept a zipped repository and unpack it for dependency extraction."""
    repo_id = uuid.uuid4().hex
    repo_dir = config.REPO_STORAGE_DIR / repo_id
    repo_dir.mkdir(parents=True, exist_ok=True)

    archive_path = repo_dir / (file.filename or "repo.zip")
    with archive_path.open("wb") as out:
        shutil.copyfileobj(file.file, out)
    shutil.unpack_archive(archive_path, repo_dir / "src")

    # TODO: extract dependencies, query Vertex AI Vector Search, run LLM upgrade analysis
    return {"repo_id": repo_id}
