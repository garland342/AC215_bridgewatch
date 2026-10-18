import os
from pathlib import Path

GCP_PROJECT = os.getenv("GCP_PROJECT", "")
GCP_REGION = os.getenv("GCP_REGION", "us-central1")

# Legacy Vector Search settings; the current retrieval scripts use Cloud SQL/pgvector.
VECTOR_INDEX_ENDPOINT = os.getenv("VECTOR_INDEX_ENDPOINT", "")
DEPLOYED_INDEX_ID = os.getenv("DEPLOYED_INDEX_ID", "")
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
EMBEDDING_DIMENSIONS = 768
LLM_MODEL = os.getenv("LLM_MODEL", "gemini-2.5-flash")

# Where uploaded repositories are stored inside the container
REPO_STORAGE_DIR = Path(os.getenv("REPO_STORAGE_DIR", "/data/repos"))
