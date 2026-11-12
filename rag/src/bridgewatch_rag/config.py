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

# Documentation search (bridgewatch_rag.retrieval). TENANT_ID matches the
# ingestion scripts.
#
# SEARCH_COLLECTIONS lists the document collections searched by default. A
# "collection" is a value of the documents.repo_id column, which ingest.py
# sets with --repo-id. Despite the column's name, these are NOT uploaded
# repositories (the 32-hex repo_id of POST /repos is a separate concept);
# they label groups of ingested documentation:
#   - "bridgewatch" (REPO_ID): the hand-curated docs in docs/sources.json;
#   - "upstream-monitor": the documents the upstream monitor's manifests list.
TENANT_ID = os.getenv("TENANT_ID", "local-demo")
SEARCH_COLLECTIONS = tuple(
    collection.strip()
    for collection in os.getenv(
        "SEARCH_COLLECTIONS", f"{os.getenv('REPO_ID', 'bridgewatch')},upstream-monitor"
    ).split(",")
    if collection.strip()
)
# The collection the upstream monitor's manifests are ingested into. GET
# /repos/{id}/dependencies takes each package's latest version from the
# documents here (see bridgewatch_rag.dependencies).
MONITOR_COLLECTION = os.getenv("MONITOR_COLLECTION", "upstream-monitor")
