# Bridgewatch architecture

Bridgewatch is a platform to assess and repair API and SDK dependency upgrades.

## Dashboard

The dashboard uses React, TypeScript and Vite.
Its source is in dashboard/src.

The current page calls /api/health and displays backend health.
Upload and upgrade-analysis interfaces are not implemented yet.

## Backend

The backend uses Python and FastAPI.
Its entry point is rag/src/bridgewatch_rag/main.py.

The current backend exposes health and repository-upload endpoints.
The upload handler does not yet perform dependency extraction or analysis.

## Networking

During frontend development, Vite forwards /api requests to the backend.
Its default backend target is localhost:8000.

In the production Docker configuration, nginx serves the dashboard
and forwards /api requests to the rag service on port 8000.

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

Unchanged embedding inputs are reused. Superseded document snapshots
remain stored, while normal searches select only current snapshots.
