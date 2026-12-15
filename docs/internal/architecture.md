# Bridgewatch architecture

Bridgewatch assesses API and SDK dependency upgrades and proposes the fixes.
Repositories connect by installing the BridgeWatch GitHub App; a Gemini agent
reviews each relevant upstream release against the repository and opens a pull
request with the fix when the code is affected (an issue when it can't decide,
nothing when it isn't affected).

## Production on GKE

The live system at https://bridgewatch.dev runs on a GKE Autopilot cluster
(manifests in `k8s/`, infrastructure in `infra/` with Pulumi, deployed by the
CD workflow after CI passes on `main`):

- **Ingress** (Google-managed certificate): `/webhook` and `/api/review` go to
  the webhook service; everything else goes to the dashboard, whose nginx
  forwards `/api/` to the backend API.
- **Webhook** (`monitor`, `bridgewatch-monitor webhook`): GitHub App events;
  subscribes repositories from their dependency files and starts a review Job
  on connect, on a push that adds a watched package, and on Review now.
- **Hourly pipeline** (CronJob, one pod): `monitor` detects releases,
  `ingest` embeds new documents into Cloud SQL, `worker` runs the reviews.
- **Backend API** (`rag`): search, connected repositories, reviews, security
  reports; reaches Cloud SQL through a proxy sidecar.
- **Shared state**: subscriptions, the outbox and review records are files in
  the `bridgewatch-511901-state` bucket, mounted at `/data/monitor` with
  Cloud Storage FUSE. Each file has one writer.
- **Identity**: Workload Identity for Google APIs; the GitHub App mints a
  one-hour token per repository.

The sections below describe the components; the local Docker setup mirrors
production except where noted.

## Dashboard

The dashboard uses React, TypeScript and Vite.
Its source is in dashboard/src.

Its pages: **Repositories** (connected repositories, from GET
/api/subscriptions), each repository's page (packages, statuses and review
history, from GET /api/repositories/{owner}/{name}), each review's page (the
agent's report and the proposed diff), and **Security findings**. The
Milestone 4 upload flow is still available at `#/upload`: users upload a
repository archive (POST /api/repos), and Auto and Iterative modes extract
dependencies, retrieve documentation, and stream Gemini recommendations from
the separate agent API (Compose only; the GKE deployment runs no agent API).

## Backend

The backend uses Python and FastAPI.
Its entry point is rag/src/bridgewatch_rag/main.py.

The backend exposes health/version metadata, connected repositories and their
reviews (`/subscriptions`, `/repositories/...`), repository-upload/listing/detail,
documentation search, dependency extraction, and saved security-report endpoints.
After upload, the dashboard calls `/repos/{repo_id}/dependencies`, `/search`,
and the agent service's streaming `/analyze` endpoint. The [API reference](backend-api.md) owns
the endpoint contract.

## Networking

During frontend development, Vite forwards /api requests to the backend.
Its default backend target is localhost:8000.

In the Docker configuration, nginx serves the dashboard
and forwards /api requests to the rag service on port 8000; agent analysis
requests under `/agent/` are routed to the agent-api service on port 8001.

## Repository storage

Uploaded repositories are stored under REPO_STORAGE_DIR.
The default value is /data/repos.

Docker Compose persists this directory using the repo-data volume.

## Documentation retrieval

The scripts in rag/scripts ingest and search documentation separately
from the FastAPI upload handler. In production, the hourly pipeline ingests
the documents the monitor records for its watched packages
(`monitor/sources.json`: changelogs, API specifications and migration guides
for 20 PyPI and npm packages) into the `upstream-monitor` collection.
docs/sources.json lists the smaller corpus used by the earlier evaluations.

Vertex AI generates 768-dimensional embeddings. Cloud SQL PostgreSQL
with pgvector stores document snapshots, searchable chunks, and vectors.
Cloud Storage retains the original Markdown snapshots.

All collections use the same database. Queries filter by tenant,
repository, embedding model, and optionally internal or external source.

The production retrieval module supports vector-only and hybrid vector/keyword
ranking. The API and labeled evaluator share this implementation. The original
command-line search remains vector-only for the earlier smoke checks.

Unchanged embedding inputs are reused. Superseded document snapshots
remain stored, while normal searches select only current snapshots.

## Managed evaluation and cloud serving

*Milestone 3. Production now runs on GKE (above).*

DVC versions frozen evaluation snapshots in GCS; Git versions labels and
configuration. Vertex runs materialization, isolated-scope ingestion, and
evaluation as separate artifact-linked tasks. Cloud Run serves the selected
collection through the authenticated search API using a SELECT-only SQL user.
Secrets come from Secret Manager and requests are recorded in Cloud Logging.
Cloud repository uploads are disabled until durable storage is configured.

See the [runbook](../RUNBOOK.md) for operational commands and
[execution evidence](../evidence/milestone3/README.md) for selected results.
