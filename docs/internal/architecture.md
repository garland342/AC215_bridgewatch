# Bridgewatch architecture

Bridgewatch assesses API and SDK dependency upgrades. Automated repair remains
future work.

## Dashboard

The dashboard uses React, TypeScript and Vite.
Its source is in dashboard/src.

The page calls /api/health and displays backend health. Users upload a
repository archive, which is sent to POST /api/repos. The page lists the
repositories stored in the rag container, read from GET /api/repos, and
shows each one's extracted files. Auto and Iterative analysis modes extract
dependencies, retrieve documentation, and stream Gemini recommendations from
the separate agent API. The security tab displays saved monitor findings.

## Backend

The backend uses Python and FastAPI.
Its entry point is rag/src/bridgewatch_rag/main.py.

The backend exposes health/version metadata, repository-upload/listing/detail,
documentation search, dependency extraction, and saved security-report endpoints.
After upload, the dashboard calls `/repos/{repo_id}/dependencies`, `/search`,
and the agent service's streaming `/analyze` endpoint. The [API reference](backend-api.md) owns
the endpoint contract.

## Networking

During frontend development, Vite forwards /api requests to the backend.
Its default backend target is localhost:8000.

In the production Docker configuration, nginx serves the dashboard
and forwards /api requests to the rag service on port 8000; agent analysis
requests under `/agent/` are routed to the agent-api service on port 8001.

## Repository storage

Uploaded repositories are stored under REPO_STORAGE_DIR.
The default value is /data/repos.

Docker Compose persists this directory using the repo-data volume.

## Documentation retrieval

The scripts in rag/scripts ingest and search documentation separately
from the FastAPI upload handler. docs/sources.json lists the sources.

Vertex AI generates 768-dimensional embeddings. Cloud SQL PostgreSQL
with pgvector stores document snapshots, searchable chunks, and vectors.
Cloud Storage retains the original Markdown snapshots.

Both external Stripe API documentation and internal Bridgewatch
documentation use the same database. Queries filter by tenant,
repository, embedding model, and optionally internal or external source.

The production retrieval module supports vector-only and hybrid vector/keyword
ranking. The API and labeled evaluator share this implementation. The original
command-line search remains vector-only for the earlier smoke checks.

Unchanged embedding inputs are reused. Superseded document snapshots
remain stored, while normal searches select only current snapshots.

## Managed evaluation and cloud serving

DVC versions frozen evaluation snapshots in GCS; Git versions labels and
configuration. Vertex runs materialization, isolated-scope ingestion, and
evaluation as separate artifact-linked tasks. Cloud Run serves the selected
collection through the authenticated search API using a SELECT-only SQL user.
Secrets come from Secret Manager and requests are recorded in Cloud Logging.
Cloud repository uploads are disabled until durable storage is configured.

See the [runbook](../RUNBOOK.md) for operational commands and
[execution evidence](../evidence/milestone3/README.md) for selected results.
