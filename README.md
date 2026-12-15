# Bridgewatch

Bridgewatch investigates API and SDK upgrades using upstream change detection,
versioned documentation retrieval, and a Gemini agent. The local dashboard
supports repository upload, dependency extraction, documentation search,
and streamed upgrade recommendations. The deployed service exposes
retrieval through an authenticated API.

For continuous maintenance, install the GitHub workflow in the repository you want BridgeWatch to edit. It detects changes to mapped upstream documentation and pushes tested migrations directly to the default branch. [Set up automatic edits](integrations/github/README.md)

## Start here

| Task | Documentation |
| --- | --- |
| Configure, run locally, evaluate, deploy, or inspect logs | [Runbook](docs/RUNBOOK.md) |
| Deploy to Kubernetes, reproduce scaling, or configure GKE promotion | [Kubernetes runbook](docs/kubernetes.md) |
| Understand the application design, data flow and code organization | [Milestone 4 design](docs/milestone4.md) |
| Understand the services and storage | [Architecture](docs/internal/architecture.md) |
| Call the backend | [API reference](docs/internal/backend-api.md) |
| Understand or run the tests, CI and coverage | [Testing](docs/TESTING.md) |
| Review measured results, screenshots, and submission evidence | [Milestone 3 evidence](docs/evidence/milestone3/README.md) |

## Milestone 4 RAG demo

Start the dashboard, seeded local pgvector database and CPU retrieval API with one command. On first use the containers download the public embedding and reranking models. No GCP account or `.env` is needed for retrieval.

```bash
docker compose -f compose.demo.yaml up --build -d dashboard
```

Open [the dashboard](http://localhost:8080), choose **Iterative**, upload `examples/ex-repo.zip`, then run **Extract** and **Search**. Expand the package to read its cited release notes. The local API exposes its [OpenAPI documentation](http://localhost:8000/docs). The demo uses the published OpenAI Python release bodies for 3.36.1 and 3.49.0, saved with their hashes. The newest indexed version is the newest in this demo corpus. The credentialed stack below supports the Gemini analysis step.

See the [Milestone 4 design and handoff](docs/milestone4.md), [retrieval stress benchmark](data/rag-stress/README.md), and [GitHub integration](integrations/github/README.md).

## Quick start

Install Docker Desktop. After startup, the dashboard is at
http://localhost:8080 and the RAG API at http://localhost:8000
([OpenAPI documentation](http://localhost:8000/docs)). The dashboard reaches
the agent API through its `/agent` proxy; the full stack below also publishes
it at http://localhost:8001.

### Credential-free demo

Start the dashboard, seeded local pgvector database, CPU retrieval API and local
agent with one command. On first use the containers download the public
embedding, reranking and Qwen models. No GCP account or `.env` is needed.

```bash
docker compose -f compose.demo.yaml up --build -d dashboard
```

Open [the dashboard](http://localhost:8080), choose **Iterative**, upload `examples/ex-repo.zip`, then run **Extract** and **Search**. Expand the package to read its cited release notes. The demo uses the published OpenAI Python release bodies for 3.36.1 and 3.49.0, saved with their hashes. The newest indexed version is the newest in this demo corpus. Select **Analyze** to run the local Qwen model on the release passages and read-only repository matches.

### Upload and dependency extraction only

Copy `.env.example` to `.env` if you have not configured the project, then
start the dashboard and API:

```bash
docker compose up --build -d rag dashboard
```

Open http://localhost:8080 to upload and inspect a repository. This basic flow
needs no Google Cloud credentials. For documentation search, follow the
[local search setup](docs/RUNBOOK.md#run-locally).

### Full stack with cloud search and the Gemini agent

With `.env` configured for the team's GCP project and Application Default
Credentials signed in:

```bash
docker compose -f compose.yaml -f compose.search.yaml --profile agent up --build -d rag dashboard agent-api
```

The agent defaults to `gemini-3.5-flash` in Vertex AI location `us`, as in
`.env.example`; the model is not served from single regions such as
`us-central1`. See the [agent README](agent/README.md).

The authenticated cloud API is
`https://bridgewatch-rag-730570661910.us-east1.run.app`. Access instructions and
an example request are in the [runbook](docs/RUNBOOK.md#deploy-and-call-the-api).

## Using the dashboard (Milestone 4)

The dashboard runs the full upgrade analysis on an uploaded repository:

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
  [monitor/sources.json](monitor/sources.json)), and the latest version is the
  newest release ingested into the documentation database. Dependencies no
  source covers are shown as "not monitored".
  `rag/scripts/tag_packages.py` backfills `packages` onto documents ingested
  before this change.
- **Step 2: retrieval.** Each query goes to documentation search, and the top-k
  passages per dependency are kept for the agent.
- **Step 3: agent recommendation.** The `agent-api` service streams the agent's
  tool calls and final verdict to the dashboard: for each dependency, update,
  keep, or insufficient evidence, with breaking changes, affected call sites,
  suggested edits, rationale, and cited evidence. A recommendation that cites a
  source the agent never retrieved is downgraded to insufficient evidence. The
  full stack uses Gemini (`--profile agent`); the demo uses local Qwen.
  Generating a pull request from the recommendation is future work. See the
  [agent README](agent/README.md).
- **Subscriptions page** (`#/subscriptions`). The repositories BridgeWatch
  tells about upstream changes, the integrations they use, how changes are
  delivered, and links to the GitHub issues its hosted analysis opened. Served
  read-only by `GET /subscriptions`.

## Hosted analysis: from an upstream release to an issue

Uploading a snapshot is one way in. BridgeWatch can also follow a GitHub
repository and analyze it automatically whenever one of its dependencies
releases, with nothing to install or configure in that repository:

```
subscribe owner/repo ─► monitor detects a release ─► notify ─► outbox ─► worker
  (reads its dependency     (hourly check, manifest)   (who uses it?)      │
   files on GitHub)                                                        ▼
            GitHub issue ◄── agent on a fresh clone ◄── shallow clone at the latest commit
```

1. `bridgewatch-monitor subscribe owner/repo` reads the repository's
   `requirements*.txt`, `pyproject.toml` and `package.json` on GitHub and
   subscribes it to the monitored integrations it uses, recording its pinned
   versions ([monitor README](monitor/README.md#notifying-subscribed-repositories)).
2. When the monitor detects a release, `notify` queues it for every
   subscriber that uses that integration and is not already on that version.
3. The worker, `bridgewatch-agent-analyze`, shallow-clones the repository,
   runs the agent on it (the same version-range review as the dashboard), and
   opens or updates a GitHub issue with the verdict, affected `path:line` call
   sites and cited evidence. The clone is read, never executed, and deleted
   ([agent README](agent/README.md#hosted-analysis)).

Two real runs: [garland342/AC215_bridgewatch#25](https://github.com/garland342/AC215_bridgewatch/issues/25)
(the sample app in `examples/`) and a second, private repository written
independently as a test, where the agent traced the breaking field into helper
functions and correctly ruled out a same-named field on another object. Both
were found affected by openai 3.37.0 while the change event was 3.60.0.

It runs locally without Google Cloud, using the demo stack's search and a
Gemini API key ([recipe](agent/README.md#try-hosted-analysis-without-google-cloud)).
Access to repositories currently uses a personal token; a GitHub App, so that
repositories are connected by installing BridgeWatch, is the next step.

Design, architecture, API contract and test strategy are in the
[Milestone 4 design document](docs/milestone4.md); see also the
[testing guide](docs/TESTING.md), the
[retrieval stress benchmark](data/rag-stress/README.md), and the
[GitHub integration](integrations/github/README.md).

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

On the hosted demo, **Security findings** follows the same repository list as
**Repositories**. The independent worker reads dependency files through the
GitHub App every five minutes. Findings are public for every listed repository,
including private repositories. The worker checks lockfiles and manifest pins, including
`requirements.txt`, and supplements them with any committed SBOMs. Only GitHub-confirmed public repositories get estimated versions.
The dashboard shows aggregate coverage and findings. Full SBOMs stay in the
worker. The hosted PR agent can open draft fixes for supported direct package
pins after validation. It never merges. See [security drafts](monitor/SECURITY.md#security-drafts)
and [GitHub App setup](monitor/SECURITY.md#github-app-repositories).

For the local ZIP upload workflow, start the independent worker with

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
serving, structured production logging, and independent vulnerability monitoring.
RAG indexing and evaluation are the project's proposed training equivalent;
no model weights are trained or fine-tuned. Acceptance of that substitution
should be confirmed with the TF. See the [evidence](docs/evidence/milestone3/README.md)
for actual execution results and limitations, and the
[runbook](docs/RUNBOOK.md) for reproduction and tests.

## Milestone 3 reproduction and evidence

### Reproduce tracked evaluation

Install `uv`, copy `.env.example` to `.env`, and configure the existing GCP/SQL
resources. Sign in with both `gcloud auth login` and
`gcloud auth application-default login`. In a separate terminal, keep the SQL
proxy running (match `PGHOST`/`PGPORT` in `.env`):

```bash
cloud-sql-proxy --address 127.0.0.1 --port 5433 \
  bridgewatch-511901:us-east1:bridgewatch-pg
```

Then, from the repository root:

```bash
uv sync --project rag --all-groups --locked
uv run --project rag --all-groups --locked dvc pull data/rag-eval/corpus.dvc
uv run --project rag --all-groups --locked python rag/scripts/run_evaluation.py --dry-run
uv run --project rag --all-groups --locked --env-file .env \
  dvc exp run -n m3-review-hybrid -S retrieval.mode=hybrid
uv run --project rag --all-groups --locked dvc exp show --no-pager
```

Use a unique experiment name on repeat runs. DVC/DVCLive is the W&B equivalent:
parameters, code/corpus hashes, retrieval metrics, per-query results, exact
vectors, and an HTML tracker report are preserved under
`rag/artifacts/evaluation/current/`. The frozen benchmark has four documents,
22 scored test questions, and four out-of-corpus diagnostics. Use the development
split for tuning; the commands above reproduce the selected test configuration.
See [evaluation setup and experiment restoration](docs/RUNBOOK.md#evaluate-and-track-runs).

### Run Vertex AI and redeploy Cloud Run

Follow the [managed pipeline commands](docs/RUNBOOK.md#run-the-managed-pipeline)
in order: set project/region variables, provision identities and secrets,
build and resolve the immutable evaluation/API images, package the frozen data,
then submit and inspect the Vertex run. The three stages materialize the
hash-checked dataset, ingest an isolated collection, and evaluate retrieval.
Each uses 1 CPU / 2 GiB with caching disabled. This workflow does not fine-tune
the embedding model.

The [Cloud Run commands](docs/RUNBOOK.md#deploy-and-call-the-api) deploy the
selected evaluated collection with `python -m deploy.manage deploy`; rerun
with a new immutable image digest to redeploy. The service uses 1 CPU / 512 MiB,
0–2 instances, Secret Manager credentials, and a SELECT-only database identity.
Exact recorded values are in [deploy/milestone3.json](deploy/milestone3.json).
These commands require access to the team's billed cloud resources; the runbook
also documents setup for another project.

### Call the deployed API

Your Google account must first be granted Cloud Run invoker access by a team
administrator, using the runbook's `deploy.manage invokers` command.

```bash
export SERVICE_URL=https://bridgewatch-rag-730570661910.us-east1.run.app
curl --fail-with-body -i -X POST "$SERVICE_URL/search" \
  -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
  -H 'Content-Type: application/json' \
  -d '{"query":"What parameters can I provide when creating a Stripe customer?","provider":"stripe","limit":3}'
```

The JSON response contains `query` and ranked `results` with passage `content`,
`source_uri`, and citation/ranking metadata. `/health` checks the process;
`/version` identifies the deployed code, model, corpus, and retrieval settings.
See the [complete endpoint and error reference](docs/internal/backend-api.md).
Cloud uploads are disabled; the repository analysis dashboard runs locally.
[Monitoring instructions](docs/RUNBOOK.md#monitor-production) explain how to
find structured requests and errors in Cloud Logging using `X-Request-ID`.

### Recorded running-system evidence

The captures below show successful **November 9, 2026 (ET)** executions,
not a new live health check. They are browser renderings of preserved records;
the original tracker HTML, raw responses, cloud task records, and source hashes
are linked in the [evidence index](docs/evidence/milestone3/README.md).

**Tracked run using DVC/DVCLive (training-equivalent evaluation).**
The selected hybrid run retrieved expected evidence within five passages for
all 22 scored questions; four out-of-corpus diagnostics still returned passages.

![DVC and DVCLive tracked evaluation with run identity, parameters, metrics, and limitations](docs/evidence/milestone3/screenshots/02-dvclive-tracking.png)

**Deployed authenticated Cloud Run request.** HTTP 200, three cited passages,
and a request ID matching the saved production log. This demonstrates the
retrieval API, not cloud deployment of the full local dashboard/agent stack.

![Recorded Cloud Run request and successful response with citations and matching log identity](docs/evidence/milestone3/screenshots/04-deployed-response.png)

Older [Milestone 2 notes](docs/archive/milestone2.md),
[wireframes](docs/archive/mockup/README.md), and the
[project proposal](docs/archive/project-proposal.pdf) are archived separately
from the current operating instructions.