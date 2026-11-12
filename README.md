# Bridgewatch

Bridgewatch assesses whether API and SDK dependency upgrades are safe to adopt.
A user uploads a repository; Bridgewatch watches the upstream APIs it depends
on, retrieves the relevant documentation, and (in later milestones) analyzes
and repairs the upgrade.

## Pipeline

```text
                         ┌───────────── compose.yaml (app stack) ─────────────┐
 browser ──▶ dashboard ──/api/*──▶ rag API ──▶ repo-data volume (/data/repos) │
            (nginx :8080)          (FastAPI :8000)          │                 │
                         │                                  ▼ read-only       │
                         │                                agent (Gemini)      │
                         │  monitor ──▶ monitor-data volume (manifests)       │
                         └──────────────────────────────────┬─────────────────┘
                                                            ▼ ingest --manifest
 compose.rag.yaml (batch job):  sources.json ─▶ ingest ─▶ Vertex AI embeddings
                                                   │            │
                                                   ▼            ▼
                                       Cloud Storage snapshots  Cloud SQL pgvector ─▶ search
```

| Component | Folder | What it does | Details |
| --- | --- | --- | --- |
| Dashboard | `dashboard/` | React UI: upload a repository, see what is stored in the rag container | this file |
| RAG API | `rag/src/` | FastAPI: `/health`, `POST /repos` (upload), `GET /repos`, `GET /repos/{id}` | [docs/internal/backend-api.md](docs/internal/backend-api.md) |
| RAG pipeline | `rag/scripts/` | Ingest docs → chunk → embed (Vertex AI) → store (Cloud SQL pgvector) → retrieve | [rag/README.md](rag/README.md), [rag/WORKFLOW.md](rag/WORKFLOW.md) |
| Monitor | `monitor/` | Detects upstream API/SDK changes on GitHub and writes ingestion manifests | [monitor/README.md](monitor/README.md) |
| Agent | `agent/` | Gemini (ADK) agent that inspects an uploaded repository read-only | [agent/README.md](agent/README.md) |

How the pieces connect:

- **Dashboard → RAG API.** The browser calls relative `/api/...` URLs. nginx
  (production) or Vite (development) strips `/api` and forwards to
  `http://rag:8000` over the Compose network `bridgewatch_default`.
- **Uploads.** `POST /repos` saves the archive and extracts it to
  `/data/repos/<repo_id>/src` on the `repo-data` volume. The agent mounts the
  same volume read-only.
- **Documentation retrieval.** A separate batch job (`compose.rag.yaml`) ingests
  the sources in [`docs/sources.json`](docs/sources.json). Upstream changes found
  by the monitor are ingested from its manifests into their own scope.
- **Documentation search.** `POST /search` on the RAG API runs hybrid (vector +
  keyword) search over the ingested documentation. The agent's
  `search_documentation` tool calls it at `http://rag:8000`; the agent never
  connects to the database itself.

## Prerequisites

- Docker Desktop (runs everything below).
- For local, non-Docker runs: [`uv`](https://docs.astral.sh/uv/) and Node 22.
- For RAG retrieval and the agent: the Google Cloud CLI, access to the team's
  GCP project (Vertex AI, Cloud SQL, Cloud Storage), and the database password
  from the team.

## 1. Configure

Every service reads one root `.env`. Create it from the template, then fill in
the values for the parts you will run (each section of the template is labeled):

```bash
cp .env.example .env
```

For anything that uses Google Cloud (RAG pipeline, retrieval, agent):

```bash
gcloud auth application-default login
```

Never commit `.env`, passwords, or the credential file. `.env` and `secrets/` are gitignored.

## 2. Run the app stack (dashboard + RAG API)

From the repository root:

```bash
docker compose up --build -d rag dashboard
```

Open http://localhost:8080. The page shows the RAG service status, an upload
form, and a table of repositories read live from `/data/repos` inside the rag
container (with the container ID). Click a repository to list its extracted files.

### Analysis pipeline (dashboard)

Selecting a repository shows three step frames, each with its status, timing
and progress, followed by the agent's recommendation:

1. **Dependency extraction + query generation**: `GET /repos/{id}/dependencies`
   reads `requirements*.txt`, `pyproject.toml` and `package.json`, takes each
   package's latest version from the documentation the upstream monitor
   ingested, and writes one query per dependency: "Are there any code breaking
   changes in openai between version 3.36.1 and the latest version 3.49.0?"
   A package is covered when a source in `monitor/sources.json` declares it
   under `packages`; others show "not monitored".
2. **Process each query**: each query goes to `POST /search`; the top-k
   passages (k is set in the dashboard) are kept.
3. **Agent analysis**: the dependencies and passages go to the agent service's
   `POST /analyze`, which streams the agent's tool calls while it works and ends
   with a per-dependency decision (update, with the code changes needed, or keep
   the repository as is), the rationale, affected call sites and cited evidence.

The toggle in the header picks the mode: **Auto** runs all three steps as soon
as an upload finishes; **Iterative** shows a button per step, each unlocked when
the step before it is done.

Steps 2 and 3 need Google Cloud: step 2 needs the search overlay
(`compose.search.yaml`), step 3 the agent service (profile `agent`):

```bash
export BRIDGEWATCH_ADC_FILE="$HOME/.config/gcloud/application_default_credentials.json"
docker compose -f compose.yaml -f compose.search.yaml --profile agent up --build -d rag dashboard agent-api
```

Set `BRIDGEWATCH_AGENT_MODEL=gemini-3.5-flash` in `.env`: `gemini-2.5-flash` is
no longer served (see [agent/README.md](agent/README.md)). Without the agent
service the dashboard still runs; the header shows it unreachable and step 3
fails with that message.

Upload from the command line instead (the multipart field must be named `file`):

```bash
curl -F "file=@myrepo.zip" http://localhost:8080/api/repos
```

Check that the upload is inside the rag container:

```bash
docker compose exec rag ls /data/repos
```

Stop the stack (uploaded repositories persist in the `repo-data` volume):

```bash
docker compose down
```

The dashboard and RAG API run without Google Cloud credentials; uploads do not
use the database yet.

### Documentation search (`POST /search`)

Searching needs the database and Vertex AI, so it is opt-in: the overlay
[`compose.search.yaml`](compose.search.yaml) adds a Cloud SQL Auth Proxy and
gives the rag service your credentials (read-only). It needs
`CLOUD_SQL_CONNECTION_NAME`, `PG*`, `GCP_PROJECT` and `GCP_REGION` in `.env`,
plus `gcloud auth application-default login`:

```bash
docker compose -f compose.yaml -f compose.search.yaml up --build -d rag dashboard
```

```bash
curl -X POST http://localhost:8000/search -H 'Content-Type: application/json' \
  -d '{"query": "openai 3.34.0 features", "provider": "openai", "limit": 3}'
```

Without the overlay, `/search` answers 503 "documentation database unavailable".
The request and response are described in [rag/README.md](rag/README.md#search-api);
`http://localhost:8000/docs` has an interactive form.

If the rag container is recreated while the dashboard keeps running, restart
the dashboard (`docker compose restart dashboard`): nginx resolves `rag` once
at startup and otherwise keeps sending `/api` requests to the old address.

### Dashboard development (hot reload)

Start the RAG API (`docker compose up -d rag`), then from `dashboard/`:

```bash
npm ci
```

```bash
npm run dev
```

Open http://localhost:5173. Vite forwards `/api` to `http://localhost:8000`.

## 3. Run the RAG pipeline (one command)

Requires `GCP_PROJECT`, `GCP_REGION`, `DOCS_BUCKET`, `PG*`, and
`CLOUD_SQL_CONNECTION_NAME` in `.env`, plus Application Default Credentials.
From the repository root:

```bash
SOURCE_COMMIT="$(git rev-parse HEAD)" docker compose -f compose.rag.yaml up --build --abort-on-container-exit --exit-code-from rag-pipeline
```

Stages: schema initialization → ingestion → cached ingestion → external
retrieval → internal retrieval → live verification. Exit code 0 means every
stage passed. The job starts its own Cloud SQL proxy inside its network, and
mounts your credentials read-only from
`~/.config/gcloud/application_default_credentials.json` (override with
`GOOGLE_ADC_FILE=/path/to/file`), and writes logs plus a versioned `run.json` to `rag/artifacts/runs/<UTC-time>/`.
A real successful run is kept in [rag/artifacts/sample/](rag/artifacts/sample/).

Remove the job's stopped containers afterwards:

```bash
docker compose -f compose.rag.yaml down
```

### One retrieval, locally

Run the Cloud SQL Auth Proxy in a separate terminal and leave it running
(`brew install cloud-sql-proxy`; use your instance's connection name):

```bash
cloud-sql-proxy --address 127.0.0.1 --port 5433 bridgewatch-511901:us-east1:bridgewatch-pg
```

Then from `rag/`:

```bash
uv sync --locked
```

```bash
uv run --env-file ../.env python scripts/search.py "Where are uploaded repositories stored?" --source internal
```

Options: `--source internal|external` (omit for both), `--repo-id` (document
scope, default `REPO_ID`), `--limit` (default 3). Output is the closest chunks
with their source and cosine distance. Ingestion and verification commands
are in [rag/README.md](rag/README.md#running-locally).

## 4. Run the upstream monitor

One-shot job; it records changes since its last run and writes a manifest:

```bash
docker compose run --rm monitor
```

Locally, from `monitor/`: `uv sync --locked`, then
`uv run --env-file ../.env bridgewatch-monitor check`. Ingesting a manifest
into the RAG scope `upstream-monitor` is described in
[rag/README.md](rag/README.md#monitored-upstream-documents).

## 5. Run the agent

On demand only (Compose profile `agent`); see [agent/README.md](agent/README.md#docker-integration)
for the credential mount and the smoke test. To inspect an uploaded repository,
take its `repo_id` from the dashboard and set
`BRIDGEWATCH_WORKSPACE_ROOT=/data/repos/<repo_id>`. With the search overlay
running, `bridgewatch-agent-retrieval-smoke` checks that the agent answers
from retrieved documentation (see the agent README).

## Tests

From `rag/` (no cloud access needed):

```bash
uv run --locked pytest -q
```

From `monitor/` and from `agent/` (the same command in each):

```bash
uv run --locked pytest -q
```

From `dashboard/` (type check, build and lint):

```bash
npm run build && npm run lint
```
