# Bridgewatch documentation retrieval

Vertex AI generates embeddings; Cloud SQL PostgreSQL/pgvector stores chunks
and their metadata; Cloud Storage keeps the original Markdown snapshots.
Sources are listed in `../docs/sources.json`.

## Running locally

Keep the Cloud SQL Auth Proxy running in a separate terminal:

```bash
cloud-sql-proxy --address 127.0.0.1 --port 5433 PROJECT:REGION:INSTANCE
```

Use the instance connection name from the Cloud SQL overview. The current
development instance is `bridgewatch-511901:us-east1:bridgewatch-pg`.

All commands below run from `rag/`, loading the repository root `.env`:

```bash
uv sync --locked
uv run --env-file ../.env python scripts/init_db.py
uv run --env-file ../.env python scripts/ingest.py --dry-run
uv run --env-file ../.env python scripts/ingest.py
uv run --env-file ../.env python scripts/verify.py
```

Dry runs fetch and inspect documents without accessing Cloud SQL, Cloud
Storage, or the embedding API. Normal ingestion makes embedding requests
only for uncached inputs. Each completed document is committed atomically;
later failures do not discard earlier completed documents. Reruns are safe
for one ingestion process at a time. Concurrent ingestion is not coordinated.

```bash
uv run --env-file ../.env python scripts/search.py \
  "Where are uploaded repositories stored?" --source internal
uv run --env-file ../.env python scripts/search.py \
  "What parameters can I provide when creating a Stripe customer?" --source external
```

Omit `--source` to search both source types. Results include original source
paths/URLs and cosine distances, not generated answers or confidence scores.

## Configuration

The root `.env` contains `GCP_PROJECT`, `GCP_REGION`, `DOCS_BUCKET`,
`PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD`,
`EMBEDDING_MODEL`, `TENANT_ID`, and `REPO_ID`. Keep it untracked.
Use `gemini-embedding-001`; the schema and scripts use 768 dimensions.
Authenticate Python through `gcloud auth application-default login`.
The project must enable `aiplatform.googleapis.com`.

On the current network, Google IPv6 connections stall. The local setting
`BRIDGEWATCH_FORCE_IPV4=1` restricts address resolution to IPv4 inside these
Python scripts only. It does not alter macOS networking, the proxy, or gcloud.
Remove it or set it to `0` on a network with working IPv6.

Stage timings are printed immediately. Database connections time out after
10 seconds; SQL statements and embedding HTTP requests have 30-second
timeouts. Embedding requests permit two attempts. These are per-operation
limits, not a total-job deadline.

## Verification and limits

`verify.py` reads the database and snapshots, checks dimensions and hashes,
checks paragraph/code chunking, runs four retrieval cases, and verifies
source/tenant/repository filtering. It makes a few billable embedding calls
and does not modify the corpus. It is a smoke check, not a retrieval benchmark
or an authorization audit.

Current retrieval uses exact cosine search. A PostgreSQL full-text index is
present, but hybrid ranking and HNSW are not implemented. Unknown API/SDK
versions remain null. No FastAPI search endpoint is wired up yet.

Cloud SQL and stored objects may incur charges while scripts are idle.
