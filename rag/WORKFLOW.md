# RAG pipeline: files, functions, and execution flow

The implemented component retrieves documentation passages with sources. It
does not yet generate answers, assess upgrade impact, or create repairs/PRs.
Vertex AI generates embeddings. Cloud SQL PostgreSQL/pgvector stores them.

## File map

```text
compose.rag.yaml                 RAG-only batch job and Cloud SQL proxy
docs/sources.json               Selected external/internal source manifest
docs/internal/*.md              Internal documents consumed by ingestion
rag/
  .env.example                  Variable names for the root .env
  Dockerfile.pipeline           Container with /workspace/{rag,docs} layout
  Dockerfile.pipeline.dockerignore  Excludes credentials and local environments
  pyproject.toml, uv.lock        Dependencies and locked versions
  sql/schema.sql                documents/chunks tables and indexes
  scripts/
    common.py                   Shared config, SQL connection, embedding client
    init_db.py                  Applies the idempotent schema
    ingest.py                   Fetches, chunks, versions, embeds, and stores
    search.py                   Embeds a question and retrieves passages
    verify.py                   Live smoke checks against known expectations
    pipeline.py                 Runs the stages and records evidence
  tests/
    conftest.py                 Test imports, placeholder config, --live option
    test_chunking.py            Fences, context, lists, and Unicode regressions
    test_cache_and_cli.py       Cache identity, scope flags, container revision
    test_pipeline.py            Logs, child failures, report/source fingerprint
    test_database.py            Live schema and temporary-table versioning tests
  artifacts/
    runs/<UTC-time>/            Generated logs and run.json (gitignored)
    sample/                     Selected real run evidence for review
  src/bridgewatch_rag/          Existing FastAPI scaffold, separate from batch RAG
```

## Start-to-finish workflow

```mermaid
flowchart TD
    Compose[compose.rag.yaml] --> Proxy[Cloud SQL proxy container]
    Compose --> Pipeline[pipeline.py: main]
    Pipeline --> Wait[wait_for_database]
    Wait --> Init[init_db.py → schema.sql]
    Init --> Ingest[ingest.py: main]
    Manifest[docs/sources.json] --> Ingest
    Ingest --> Read[read_source]
    Read --> Chunk[split_sections → chunk_document]
    Chunk --> Cache[embedding_input → digest → cache lookup]
    Cache --> Embed[common.embed for missing inputs]
    Embed --> SQL[Cloud SQL: chunks and vectors]
    Cache --> SQL
    Ingest --> GCS[Cloud Storage: original Markdown snapshot]
    Ingest --> Versions[mark_versions → current/superseded documents]
    Versions --> Cached[Repeat ingestion to demonstrate cache reuse]
    Cached --> Search[search.py: search]
    Search --> Query[common.embed with RETRIEVAL_QUERY]
    Query --> SQL
    SQL --> Context[Passages, source URLs, distances]
    Context --> Verify[verify.py]
    Verify --> Evidence[Logs + versioned run.json]
```

### 1. Configuration and startup: common.py

- `ROOT` identifies the repository-shaped root. Locally it is the checkout;
  inside the pipeline image it is `/workspace`.
- `source_commit()` uses `SOURCE_COMMIT` in a container and Git locally.
- `connect()` opens PostgreSQL with timeouts and registers pgvector types.
  It uses autocommit so waiting for external services doesn't leave a database
  transaction open. Ingestion explicitly opens short write transactions.
- `embedding_client()` caches one Google Gen AI client per Python process.
- `embed(text, task_type)` requests 768 dimensions from the configured model
  and validates the returned vector shape. Documents use
  `RETRIEVAL_DOCUMENT`; questions use `RETRIEVAL_QUERY`.
- `log()` prints elapsed time immediately.

The optional IPv4 workaround changes address resolution inside the Python
process only. Credentials come from ADC; PostgreSQL credentials come from
environment variables. Neither is copied into the pipeline image.

### 2. Database initialization: init_db.py → sql/schema.sql

The first stage creates the vector extension and tables if absent.

| Table | Role |
| --- | --- |
| `documents` | Versioned source snapshots, provenance JSON, GCS URI, current flag |
| `chunks` | Passage text, embedding-input hash, model, 768-dimensional vector |

The `chunks` primary key is `(document_id, position)`. Re-inserting the same
snapshot does not duplicate its chunks. A GIN full-text index exists, but the
current search query uses exact cosine distance, not hybrid ranking or HNSW.

### 3. Ingestion: ingest.py

`main()` coordinates the following steps:

1. Read the default source manifest or `--manifest`, and choose the repo scope.
2. Skip unsupported formats explicitly (`openapi_json` is not parsed yet).
3. `read_source()` downloads external UTF-8 Markdown or reads an internal file.
4. `split_sections()` recognizes headings outside fences and keeps heading
   ancestry as context. `chunk_document()` groups paragraphs, targeting about
   700 tokens. Existing blocks up to 1400 tokens may remain intact to preserve
   examples. Token counts are tiktoken approximations for the Vertex model.
5. `split_oversized_block()` handles long lists and code examples. Code
   continuations receive their language/fences again. `split_long_line()`
   preserves Unicode characters when subdividing long prose lines.
6. Build a source snapshot identity from scope, manifest metadata, content,
   model, code revision for internal sources, and chunker version.
7. `embedding_input()` attaches stable document/section context. `digest()`
   hashes that input. A matching tenant/model/input hash reuses a vector;
   otherwise `common.embed()` calls Vertex.
8. Upload the original Markdown to GCS.
9. In one transaction, `mark_versions()` retires superseded snapshots and
   inserts the document/chunks. Network calls finish before write locks begin.

`--dry-run` stops after collection/chunking; it makes no DB/GCS/model calls.
Ingestion commits per document. A later failure preserves earlier documents,
but uncached vectors generated before a failed document commit may need to be
generated again. Run one ingestion process per scope at a time.

### 4. Search: search.py

`main()` parses the question, `--source`, `--repo-id`, and `--limit`, then calls
`search()`. The function embeds the question, opens SQL, applies tenant/repo/
current/model/source filters, sorts using cosine distance (`<=>`), and returns
the best passages. Smaller distance indicates a closer vector match, not a
confidence probability. Even an unrelated question can have nearest matches.

Search reads the corpus; it doesn't crawl docs or generate an answer. Queries
currently embed again on every invocation. A repo scope is a filter, not a
complete user-authorization system.

### 5. Live checks: verify.py

The verifier compares the default manifest with the current default scope,
validates vectors, downloads/hash-checks snapshots, exercises short/oversized
fences, and checks four expected retrieval cases. Expected evidence must occur
in the top three. Unknown tenant/repo scopes must return nothing. It makes six
query-embedding requests and does not alter the corpus.

Import guards (`if __name__ == '__main__'`) let verification/tests import
chunking or search functions without starting ingestion.

### 6. Orchestration and evidence: pipeline.py

- `wait_for_database()` waits for an authenticated SQL connection before
  initialization. It doesn't assume that a started proxy is already ready.
- `run_step()` starts a CLI stage, streams output, writes its log, and records
  its exit code/time. A failing stage stops the workflow.
- `code_fingerprint()` hashes actual runtime source/config files, including
  uncommitted changes, alongside the Git revision.
- `write_report()` saves run state, including failures. Each run gets its own
  directory. The report also records model/package/chunker versions, source
  manifest hash, database versions, and exact current document snapshots.

## How to test and learn the component

Read in this order: `schema.sql` → `common.py` → `ingest.py` → `search.py` →
`verify.py` → `pipeline.py` → `compose.rag.yaml`/`Dockerfile.pipeline`.

Use `README.md` for copyable commands. Unit tests need no GCP/database calls;
`pytest --live` needs SQL access; `verify.py` also needs Vertex and GCS; the
container pipeline tests all six stages together. Start with a dry run when
changing sources, and inspect the source citation in search results before
assuming retrieval is useful.
