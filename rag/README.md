# Bridgewatch documentation retrieval

Vertex AI generates embeddings; Cloud SQL PostgreSQL/pgvector stores chunks
and their metadata; Cloud Storage keeps the original Markdown snapshots.
Sources are listed in `../docs/sources.json`. Start with [WORKFLOW.md](WORKFLOW.md)
for a file/function walkthrough, [MILESTONE2.md](MILESTONE2.md) for submission
evidence, and [EXPERIMENTS.md](EXPERIMENTS.md) for measured results.

## One-command container pipeline

Prerequisites: Docker Desktop, an existing Cloud SQL database and Cloud Storage
bucket, and Google Cloud permissions for the database proxy, embeddings, and
bucket objects. The pipeline does not provision or resize cloud resources.

1. Run `gcloud auth application-default login` if ADC is not configured.
2. Create/update the repository root `.env` using the variable names in the
   `rag/` section of [`../.env.example`](../.env.example). Preserve an
   existing `.env` rather than overwriting it. Set `CLOUD_SQL_CONNECTION_NAME`
   to your existing instance.
3. From the repository root, run:

```bash
SOURCE_COMMIT="$(git rev-parse HEAD)" \
docker compose -f compose.rag.yaml up --build \
  --abort-on-container-exit --exit-code-from rag-pipeline
```

This runs schema initialization → ingestion → cached ingestion → external
retrieval → internal retrieval → live verification. Exit code 0 means every
stage passed. It starts its own proxy inside the Compose network, so no host
proxy terminal is required. Credentials are mounted read-only from your local
ADC file; they are not copied into the image. No host port is published.

The job saves streaming logs and `run.json` under `rag/artifacts/runs/<UTC-time>/`.
`run.json` records code/manifest hashes, package/model/chunker versions,
document snapshot IDs/URIs, timings, and exit codes. It also fingerprints the
actual source files so uncommitted changes are distinguishable from the Git
revision. New runs never overwrite old evidence. Ordinary runs are gitignored;
[`artifacts/sample/`](artifacts/sample/) contains selected real evidence.

The pipeline and its proxy stop after completion. Cloud SQL itself stays
running. The proxy may show exit 143/SIGTERM during this normal shutdown; the
job's exit code (selected by `--exit-code-from rag-pipeline`) determines success.
To remove only this job's stopped containers/network:

```bash
SOURCE_COMMIT="$(git rev-parse HEAD)" docker compose -f compose.rag.yaml down
```

This separate Compose file does not start the monitor or dashboard. Upstream
manifest ingestion remains an explicit, separate command below.

## Running locally

Keep the Cloud SQL Auth Proxy running in a separate terminal:

```bash
cloud-sql-proxy --address 127.0.0.1 --port 5433 bridgewatch-511901:us-east1:bridgewatch-pg
```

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

### Monitored upstream documents

`bridgewatch-monitor manifest` (see `../monitor/README.md`) writes manifests of
changed upstream documents (specs, changelogs, upgrade guides). Ingest one into
its own repository scope; `--repo-id` is required with `--manifest` and must
differ from `REPO_ID`, so `verify.py`'s scope keeps matching `docs/sources.json`:

```bash
uv run --env-file ../.env python scripts/ingest.py --dry-run \
  --manifest ../monitor/data/manifests/<file>.json --repo-id upstream-monitor
uv run --env-file ../.env python scripts/ingest.py \
  --manifest ../monitor/data/manifests/<file>.json --repo-id upstream-monitor
```

Entries whose `format` has no chunker yet (`openapi_json`) are skipped and
logged. Manifest entries carry a `document_key` (`repository:path`); among the
versions of one key, the latest `committed_at` is current, even if an older
version is ingested later. Hand-written sources keep one current version per
`source_uri`. `scripts/search.py` and `verify.py` read one scope, so these
documents only appear there when selecting that scope (the API's `POST /search`
searches both collections by default; see below):

```bash
uv run --env-file ../.env python scripts/search.py \
  "What changed in the SDK?" --repo-id upstream-monitor --limit 3
```

A block over 1400 tokens (e.g. a long list without blank lines in an upstream
changelog) is split between lines. Oversized fenced examples retain balanced
fences and their language label on every continuation. A single code line too
large for the budget is rejected rather than silently changing the code.
Unchanged passages use a stable `document_key` in their embedding input, so a
different release label in the title does not invalidate the embedding cache.

## Search API

`POST /search` (in `src/bridgewatch_rag/main.py`, logic in
`src/bridgewatch_rag/retrieval.py`) is the search used by the agent and, later,
the dashboard. Unlike `scripts/search.py`, which is vector-only and kept
unchanged for `verify.py`, it runs **hybrid search**: the 50 nearest chunks by
cosine distance and the 50 best keyword matches (Postgres full-text search on
`chunks.search_text`, query words OR'd) are merged by Reciprocal Rank Fusion
(score = Σ 1/(60 + rank)). Keyword matching makes exact strings such as version
numbers (`3.34.0`) count; dotted names are single tokens, so `images.generate`
does not keyword-match `client.images.generate`.

Request body:

| Field | Type | Default |
| --- | --- | --- |
| `query` | string, 1–2000 characters | required |
| `provider` | string or null (e.g. `"openai"`) | null: all providers |
| `source_type` | `"external"`, `"internal"` or null | `"external"` |
| `limit` | integer 1–20 | 5 |

The response is `{"query": ..., "results": [...]}`; each result has `rank`,
`score`, `vector_rank`, `keyword_rank`, `distance`, `content` (starting with its
`Section:` path), `title`, `provider`, `source_type`, `collection`,
`source_uri`, `document_key`, `commit_sha`, `committed_at`, `sdk_version` and
`api_version` (provenance fields are null for hand-written sources).
Invalid input is 422; an unreachable database or failed query embedding is 503
with a generic message (details are logged, not returned). Each request uses
its own read-only database session.

Searched collections come from `SEARCH_COLLECTIONS` (default
`<REPO_ID>,upstream-monitor`). A collection is a value of the
`documents.repo_id` column set by `ingest.py --repo-id`, not an uploaded
repository. To run the API with search in Docker, see the root README
(`compose.search.yaml`).

## Configuration

The root `.env` contains `GCP_PROJECT`, `GCP_REGION`, `DOCS_BUCKET`,
`PGHOST`, `PGPORT`, `PGDATABASE`, `PGUSER`, `PGPASSWORD`,
`EMBEDDING_MODEL`, `TENANT_ID`, and `REPO_ID`, and optionally
`SEARCH_COLLECTIONS` for the API's search. Keep it untracked.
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

## Tests and verification

From `rag/`:

```bash
# Unit/regression tests: no database, GCS, or embedding requests.
uv run --locked pytest -q

# Also check the live schema and out-of-order versioning using temporary tables.
uv run --locked --env-file ../.env pytest -q --live

# Full live storage/retrieval smoke check (makes query-embedding requests).
uv run --locked --env-file ../.env python scripts/verify.py
```

The live pytest checks need the host proxy described above. Temporary test
tables disappear when their connections close; production corpus rows are not
changed. The first use of tiktoken may download its vocabulary; the pipeline
image preloads that vocabulary during its build.

## Verification and limits

`verify.py` reads the database and snapshots, checks dimensions and hashes,
checks paragraph/code chunking including oversized examples, runs four retrieval cases, and verifies
source/tenant/repository filtering. It makes a few billable embedding calls
and does not modify the corpus. It is a smoke check, not a retrieval benchmark
or an authorization audit.

The API implements vector-only and hybrid vector/keyword retrieval, with
hybrid ranking as the local default. HNSW is not implemented. Unknown API/SDK
versions remain null. The tracked benchmark, managed pipeline and authenticated
Cloud Run deployment are documented in [the Milestone 3 runbook](../docs/MILESTONE3.md).

Cloud SQL and stored objects may incur charges while scripts are idle.
