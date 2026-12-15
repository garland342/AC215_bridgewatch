# RAG implementation reference

This package is the backend API for the whole dashboard, not only retrieval:
besides documentation search it serves connected repositories, their
subscriptions and review history, and security findings (see the
[API reference](../docs/internal/backend-api.md)). In production it runs as the
`api` Deployment ([k8s/api.yaml](../k8s/api.yaml)), with a Cloud SQL proxy
sidecar and the shared state bucket mounted read-only.

Bridgewatch retrieves versioned documentation passages using Vertex embeddings,
Cloud SQL PostgreSQL/pgvector, and optional keyword/vector rank fusion. GCS
stores original source snapshots. For all setup, ingestion, evaluation, and
cloud commands, use the [runbook](../docs/RUNBOOK.md). The
[API reference](../docs/internal/backend-api.md) owns the HTTP contract; the
[dataset reference](../data/rag-eval/README.md) owns frozen inputs and labels.

## File map

| Path | Responsibility |
| --- | --- |
| `sql/schema.sql` | Documents, chunks, vector types, and indexes |
| `scripts/common.py` | Environment, SQL connections, cached Vertex client, embedding validation |
| `scripts/ingest.py` | Read, chunk, version, embed/cache, and commit source snapshots |
| `src/bridgewatch_rag/snapshots.py` | Verify snapshot bytes, safe paths, and corpus identity |
| `src/bridgewatch_rag/retrieval.py` | Production vector/hybrid SQL, filters, citation fields |
| `src/bridgewatch_rag/main.py` | HTTP endpoints and dependency/error handling |
| `src/bridgewatch_rag/subscriptions.py` | `GET /subscriptions`: connected repositories, latest reviews, Review now state, supported packages |
| `src/bridgewatch_rag/repositories.py` | `GET /repositories/{owner}/{name}` and `.../reviews/{id}`: one repository's packages and reviews, and one review's report and diff |
| `src/bridgewatch_rag/security_reports.py` | `GET /security/reports`: findings published by the security monitor |
| `src/bridgewatch_rag/dependencies.py`, `documents.py`, `registry.py` | Dependency-file parsing, document-format parsing (markdown, OpenAPI JSON/YAML), and registry lookups |
| `src/bridgewatch_rag/config.py`, `local_models.py` | Settings from the environment; local embedding and reranking models for the credential-free demo |
| `src/bridgewatch_rag/observability.py` | Structured request logs and deployment metadata |
| `src/bridgewatch_rag/evaluation.py` | Labels, corpus checks, paired metrics, vectors, and DVCLive reports |
| `scripts/freeze_corpus.py` | Capture new immutable evaluation inputs |
| `scripts/run_evaluation.py` | Local frozen ingestion/evaluation orchestration |
| `scripts/evaluate.py` | Evaluation CLI |
| `scripts/cloud_workflow.py` | Managed materialize/ingest/evaluate task entrypoints |
| `scripts/provision_database.py` | Secret setup and a restricted serving role |
| `scripts/search.py`, `scripts/verify.py`, `scripts/pipeline.py` | Original vector CLI, live smoke checks, and six-stage batch workflow |
| `scripts/init_db.py`, `scripts/tag_packages.py`, `scripts/watch_repo.py` | Database setup, package tagging of chunks, and the earlier GitHub Action's repository watcher |
| `scripts/stress_retrieval.py`, `scripts/calibrate_release.py` | Retrieval stress benchmark and release-gate calibration |
| `tests/` | Offline regressions plus explicitly enabled SQL/model checks |

## Data flow

```text
manifest → read or verify frozen bytes → heading-aware chunks
         → reuse/generate embeddings → GCS snapshot + SQL transaction
query → query embedding → scoped SQL retrieval → ranked passages + citations
```

`documents` stores source identity, metadata, raw GCS URI, and current/superseded
state. `chunks` stores text, embedding-input hash, model, and a 768-dimensional
vector. Its primary key is `(document_id, position)`; a GIN index supports
PostgreSQL full-text retrieval. HNSW is not implemented.

## Ingestion and versioning

The default manifest is [`docs/sources.json`](../docs/sources.json). A manifest
with `snapshot_path` and `sha256` loads verified bytes relative to that manifest
while keeping the original `source_uri` for citations. Normal sources are read
from internal files or external UTF-8 URLs. The format parsers accept Markdown, plain text, RST, HTML, JSON, YAML and OpenAPI JSON/YAML. HTML retains alternative text and captions.

The chunker follows Markdown headings outside code fences, packs paragraphs to
approximately 700 tokens, and retains blocks up to about 1400 tokens where that
preserves examples. Oversized fenced examples keep balanced fences/language
labels on continuations. Oversized individual lines split at Unicode boundaries. Token counts are tiktoken approximations for the hosted model.

`embedding_input()` adds stable document and section context. Matching
tenant/model/input hashes reuse vectors, so a changed release title alone does
not invalidate cached content. Documents use `RETRIEVAL_DOCUMENT`; queries use
`RETRIEVAL_QUERY`, with 768 dimensions validated before SQL.

Network work finishes before each short document transaction. `mark_versions()`
retires superseded snapshots and commits the document/chunks atomically. A later
failure retains earlier completed documents; uncached vectors from an
uncommitted document may need regeneration. Run one ingestion per scope at a time.

Monitor manifests require `--manifest` and a separate `--repo-id`, usually
`upstream-monitor`. For versioned `document_key` entries, the latest
`committed_at` stays current regardless of ingestion order. Unversioned sources
keep one current snapshot per URI. Unsupported binary formats are logged and skipped.

## Retrieval

The API and evaluator share `retrieval.search`. Both vector and hybrid modes
filter by tenant, collections, current snapshots, embedding model, and optional
provider/source type. `SEARCH_COLLECTIONS` defaults to `<REPO_ID>,upstream-monitor`.
These collection labels are documentation scopes, not uploaded repository IDs.

Hybrid retrieval combines the top 50 vector and keyword candidates by
Reciprocal Rank Fusion, using `sum(1 / (60 + rank))` by default. Configure
`RETRIEVAL_MODE`, `RETRIEVAL_CANDIDATES`, and `RETRIEVAL_RRF_K`; evaluation can pass
explicit settings. PostgreSQL's English tokenizer keeps dotted identifiers
whole, so `images.generate` need not keyword-match `client.images.generate`.
Vector distance is a ranking signal, not a confidence probability.

The original `scripts/search.py` remains vector-only and searches one scope;
`verify.py` uses it for four smoke cases. Neither is the labeled production
retrieval benchmark. Search returns passages and provenance; it does not fetch
sources again or generate an answer. Scope filters do not replace authentication.

## Configuration and limits

Use the root [`.env.example`](../.env.example) for the supported settings.
PostgreSQL uses `PG*` values; Python cloud clients use ADC. Cloud workers use
runtime identities and Secret Manager, with a read-only serving database user.
The optional `BRIDGEWATCH_FORCE_IPV4=1` workaround affects the original scripts'
process only; it does not change host networking.

Database connections time out after 10 seconds. SQL and embedding requests have
30-second per-operation limits; embedding calls permit two attempts. These are
not a total workflow deadline. The batch image preloads tiktoken vocabulary.
Cloud SQL and GCS can incur charges while local scripts are stopped.

Evaluation verifies corpus hashes against the actual database, uses a consistent
read-only snapshot, reuses each query vector across modes, and records execution
order and separate timing. It saves exact vector inputs and failure/success
reports. See the [runbook](../docs/RUNBOOK.md#evaluate-and-track-runs) and
[evidence](../docs/evidence/milestone3/README.md) for reproduction and measured
results; [older measurements](../docs/archive/milestone2.md) are archived.
