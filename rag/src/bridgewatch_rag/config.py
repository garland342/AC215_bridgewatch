import os
from pathlib import Path


def _integer_setting(name: str, default: int) -> int:
    try:
        value = int(os.getenv(name, str(default)))
    except ValueError as error:
        raise ValueError(f"{name} must be an integer between 1 and 10000") from error
    if not 1 <= value <= 10000:
        raise ValueError(f"{name} must be an integer between 1 and 10000")
    return value


GCP_PROJECT = os.getenv("GCP_PROJECT", "")
GCP_REGION = os.getenv("GCP_REGION", "us-central1")

# Legacy Vector Search settings; the current retrieval scripts use Cloud SQL/pgvector.
VECTOR_INDEX_ENDPOINT = os.getenv("VECTOR_INDEX_ENDPOINT", "")
DEPLOYED_INDEX_ID = os.getenv("DEPLOYED_INDEX_ID", "")
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
EMBEDDING_DIMENSIONS = 768
LLM_MODEL = os.getenv("LLM_MODEL", "gemini-2.5-flash")
RERANK_ENABLED = os.getenv("RETRIEVAL_RERANK", "false").lower() == "true"
RETRIEVAL_MIN_SIMILARITY = None
if value := os.getenv("RETRIEVAL_MIN_SIMILARITY"):
    RETRIEVAL_MIN_SIMILARITY = float(value)
    if not -1 <= RETRIEVAL_MIN_SIMILARITY <= 1:
        raise ValueError("RETRIEVAL_MIN_SIMILARITY must be between -1 and 1")
RETRIEVAL_MODE = os.getenv("RETRIEVAL_MODE", "hybrid").strip().lower()
RETRIEVAL_CANDIDATES = _integer_setting("RETRIEVAL_CANDIDATES", 50)
RETRIEVAL_RRF_K = _integer_setting("RETRIEVAL_RRF_K", 60)

# Where uploaded repositories are stored inside the container
REPO_STORAGE_DIR = Path(os.getenv("REPO_STORAGE_DIR", "/data/repos"))

# Monitor report volume is mounted read-only in the RAG container.
MONITOR_DATA_DIR = Path(os.getenv("MONITOR_DATA_DIR", "/data/monitor"))
SECURITY_REPORT_MAX_AGE_SECONDS = 900
SECURITY_SNAPSHOT = os.getenv("BRIDGEWATCH_SECURITY_SNAPSHOT")

# Upstream-change subscriptions, shown read-only on the dashboard: the
# monitor's subscribers.json and the hosted analysis worker's reports.
SUBSCRIBERS_PATH = Path(os.getenv("BRIDGEWATCH_SUBSCRIBERS_PATH", "/data/subscriptions/subscribers.json"))
SUBSCRIPTION_REPORTS_PATH = Path(
    os.getenv("BRIDGEWATCH_SUBSCRIPTION_REPORTS_PATH", "/data/subscriptions/outbox/reports.jsonl")
)
# The BridgeWatch GitHub App's URL name (its "slug", e.g. bridgewatch-ac-215),
# for the dashboard's Install button. Empty hides the button, e.g. where no App
# is registered. A setting rather than a constant, so another App (a teammate's
# test App, a production one) needs no code change.
APP_SLUG = os.getenv("BRIDGEWATCH_APP_SLUG", "").strip()
# The monitor's sources.json, for the "Supported packages" list. In the cluster
# the webhook publishes its copy next to subscribers.json; missing = hidden.
SOURCES_PATH = Path(os.getenv("BRIDGEWATCH_SOURCES_PATH", "/data/sources.json"))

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
