# Bridgewatch

Bridgewatch investigates API and SDK upgrades using upstream change detection,
versioned documentation retrieval, and a Gemini agent. The local dashboard
supports repository upload and inspection. The deployed service exposes
retrieval through an authenticated API; automatic repair is future work.

## Start here

| Task | Documentation |
| --- | --- |
| Configure, run locally, evaluate, deploy, or inspect logs | [Runbook](docs/RUNBOOK.md) |
| Understand the services and storage | [Architecture](docs/internal/architecture.md) |
| Call the backend | [API reference](docs/internal/backend-api.md) |
| Review measured results, screenshots, and submission evidence | [Milestone 3 evidence](docs/evidence/milestone3/README.md) |

## Quick start

Install Docker Desktop for the local app. Copy `.env.example` to `.env` if you
have not configured the project, then start the dashboard and API:

```bash
docker compose up --build -d rag dashboard
```

Open http://localhost:8080 to upload and inspect a repository. This basic flow
needs no Google Cloud credentials. For documentation search, follow the
[local search setup](docs/RUNBOOK.md#run-locally).

The authenticated cloud API is
`https://bridgewatch-rag-730570661910.us-east1.run.app`. Access instructions and
an example request are in the [runbook](docs/RUNBOOK.md#deploy-and-call-the-api).

## Repository map

| Path | Purpose |
| --- | --- |
| `dashboard/` | React/Vite repository upload/browser and security findings by repository |
| [rag/](rag/README.md) | FastAPI, ingestion, chunking, vector/hybrid retrieval, and evaluation |
| [monitor/](monitor/README.md) | Upstream change detection, manifests, and polling |
| [agent/](agent/README.md) | Gemini agent and repository/retrieval tools |
| `pipelines/` | Managed Vertex workflow and packaging commands |
| `deploy/` | Cloud Run setup, deployment, verification, and selected configuration |
| [data/rag-eval/](data/rag-eval/README.md) | Frozen DVC corpus and labeled evaluation queries |
| [contracts/](contracts/README.md) | Monitor-to-agent change-event schema |
| [examples/](examples/README.md) | Illustrative repositories and investigation reports |
| `docs/` | Runbook, API/architecture references, evidence, and historical material |

Generated runs live in ignored `artifacts/` and `rag/artifacts/` directories.
Selected submission evidence lives under `docs/evidence/`. Dependency lockfiles,
DVC pointers, and frozen evaluation inputs are part of the reproducible system.

## Emergency security monitoring

Start the independent security worker:

```bash
docker compose up --build -d security-monitor
```

It scans uploaded repositories every five minutes using CVE, OSV, GitHub
advisories, and CISA KEV, with persistent emergency events and an upgrade gate
that preserves validation checks. Initial CVE bootstrap downloads the full
catalog. Setup, coverage, health monitoring, and scheduler integration are in
[monitor/SECURITY.md](monitor/SECURITY.md).

## Milestone 3 changes

Since Milestone 2, the project added DVC/DVCLive tracking, labeled vector/hybrid
retrieval evaluation, a three-stage Vertex pipeline, authenticated Cloud Run
serving, and structured production logging. RAG evaluation is used as the
project's training equivalent. See the [evidence](docs/evidence/milestone3/README.md)
for actual execution results and limitations, and the
[runbook](docs/RUNBOOK.md) for reproduction and tests.

The dashboard now runs the full upgrade analysis on an uploaded repository:

- **Auto and Iterative modes.** Auto runs every step as soon as a repository is
  uploaded; Iterative runs each step from its own button. Each step shows its
  own status, elapsed time, and progress.
- **Step 1: dependency extraction and query generation.**
  `GET /repos/{id}/dependencies` parses `requirements*.txt`, `pyproject.toml`,
  and `package.json`, and generates one question per dependency, e.g. "Are
  there any code breaking changes in openai between version 3.36.1 and the
  latest version 3.49.0?"
- **Latest versions come from the upstream monitor, not public registries.** A
  monitored source declares the packages it publishes (`packages` in
  [monitor/sources.json](monitor/README.md)), and the latest version is the
  newest release ingested into the documentation database. Dependencies no
  source covers are shown as "not monitored".
  `rag/scripts/tag_packages.py` backfills `packages` onto documents ingested
  before this change.
- **Step 2: retrieval.** Each query goes to documentation search, and the top-k
  passages per dependency are kept for the agent.
- **Step 3: agent recommendation.** A new `agent-api` service (`--profile agent`)
  streams the Gemini agent's tool calls and final verdict to the dashboard: for
  each dependency, update or keep, with breaking changes, affected call sites,
  suggested edits, rationale, and cited evidence. Generating a pull request from
  the recommendation is future work. See the [agent README](agent/README.md).

Run the full stack with search and the agent:

```bash
docker compose -f compose.yaml -f compose.search.yaml --profile agent up --build -d rag dashboard agent-api
```

The agent's model needs `GOOGLE_CLOUD_LOCATION=us` (or `global`) in `.env`,
because gemini-3.5-flash is not served from `us-central1`.

Older [Milestone 2 notes](docs/archive/milestone2.md),
[wireframes](docs/archive/mockup/README.md), and the
[project proposal](docs/archive/project-proposal.pdf) are archived separately
from the current operating instructions.
