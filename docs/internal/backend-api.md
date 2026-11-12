# Bridgewatch backend API

Source: rag/src/bridgewatch_rag/main.py

## GET /health

Returns a JSON object containing status "ok" and service "rag".

The dashboard uses this endpoint to check backend connectivity.

This endpoint checks the process only. A successful `POST /search` verifies
the model and database path. `GET /version` reports the source commit, deployed
revision, corpus version, embedding model and retrieval mode.

## POST /search

Accepts JSON with `query` (required, 1–2000 characters), optional `provider`,
`source_type` (`external`, `internal`, or null; default `external`), and `limit`
(1–20; default 5). Returns `query` and ranked `results` containing passage
content, source URLs, ranking information and document provenance. Search uses
Vertex query embeddings and Cloud SQL pgvector, with hybrid ranking by default.

```bash
curl -X POST "$SERVICE_URL/search" -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
  -d '{"query":"What parameters can I provide when creating a Stripe customer?","provider":"stripe","limit":5}'
```

Invalid requests return 422. Unavailable database/embedding services return 503
with a generic error. Every response includes `X-Request-ID` and
`X-Corpus-Version`. Structured request logs include route, status, duration,
request ID and deployment/corpus metadata; authorization and query text are
excluded from these request records.

Repository endpoints below return 503 when `UPLOADS_ENABLED=false`, the setting
used for the Cloud Run search deployment. Local Compose retains repository
uploads. Durable repository storage is required before enabling that workflow
across Cloud Run instances.

## POST /repos

Accepts a multipart file field named file.

The handler generates a UUID repository ID, creates a directory under
REPO_STORAGE_DIR, saves the uploaded archive, and extracts it into a
src subdirectory.

Only the base name of the uploaded filename is used. If the archive cannot be
unpacked, the repository directory is removed and the endpoint returns 400.

Returns a JSON object containing repo_id, archive, and file_count.

The handler stops after archive extraction; the dashboard then calls
GET /repos/{repo_id}/dependencies, POST /search and the agent's POST /analyze.

## GET /repos

Lists the repositories found under REPO_STORAGE_DIR, newest first. Returns
container (the RAG container's hostname), storage_dir, and repos. Each repo
has repo_id, archive, path, uploaded_at, file_count, and total_bytes.

The dashboard uses this endpoint to show which uploads are stored in the RAG
container.

## GET /repos/{repo_id}

Returns one repository's summary plus files: the extracted files under src,
each with a relative path and size. At most 1000 files are listed; truncated
is true when more exist. Unknown or malformed IDs return 404.


## GET /repos/{repo_id}/dependencies

Extracts the repository's dependencies from requirements*.txt, pyproject.toml
(PEP 621, dependency groups, Poetry) and package.json, skipping node_modules,
virtualenvs and build output. Returns repo_id and dependencies; each has name,
ecosystem (pypi or npm), specifier, version (the pin or lower bound), pinned,
manifest, latest_version and query, the breaking-change question sent to
POST /search.

latest_version is the newest release among the documents ingested into the
monitor's collection (MONITOR_COLLECTION, default upstream-monitor; returned
as versions_from) whose metadata lists the package under packages. Versions
are compared numerically and prereleases are ignored. It is null for packages
no monitored source declares. If the database cannot be reached, the
dependencies are still returned, all without latest_version, and
versions_error says why. Unknown or malformed IDs return 404.
