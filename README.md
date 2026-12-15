# Bridgewatch

Bridgewatch investigates API and SDK upgrades using upstream change detection,
versioned documentation retrieval, and a Gemini agent.

**In production** ([bridgewatch.dev](https://bridgewatch.dev)), Bridgewatch is a
GitHub App. Installing it on a repository subscribes the repository to the
packages it uses. When a watched SDK releases, or when the repository connects
or adds a package, a Gemini agent reviews the repository and opens a pull
request with the fix when the code is affected (an issue when it can't decide;
nothing when it is not affected). It runs on GKE Autopilot, built with Pulumi
and deployed by GitHub Actions; see [Hosted analysis](#hosted-analysis-from-an-upstream-release-to-a-pull-request)
and [Production deployment](#production-deployment-gke).

The local dashboard demo below (repository upload, dependency extraction,
documentation search and streamed recommendations) is the Milestone 4 flow and
still runs without any cloud account. An earlier GitHub Actions integration is
documented in [integrations/github](integrations/github/README.md).

## Start here

| Task | Documentation |
| --- | --- |
| Configure, run locally, evaluate, deploy, or inspect logs | [Runbook](docs/RUNBOOK.md) |
| Operate the production cluster (deploy, logs, run the pipeline, Pulumi) | [Runbook: operate production](docs/RUNBOOK.md#operate-production-gke) |
| Understand CI's Kubernetes gate (kind) and its ML acceptance criteria | [Kubernetes gate](docs/kubernetes.md) |
| Understand the application design, data flow and code organization | [Milestone 4 design](docs/milestone4.md) |
| Understand the services and storage | [Architecture](docs/internal/architecture.md) |
| Call the backend | [API reference](docs/internal/backend-api.md) |
| Understand or run the tests, CI and coverage | [Testing](docs/TESTING.md) |
| Review measured results, screenshots, and submission evidence | [Milestone 3 evidence](docs/evidence/milestone3/README.md), [Milestone 4 evidence](docs/evidence/milestone4/README.md) |
| See how the production cluster, infrastructure and CD are defined | [Production deployment](#production-deployment-gke): [k8s/](k8s/), [infra/](infra/__main__.py), [CD workflow](.github/workflows/deploy.yml) |
| Evaluate the review agent (19 labeled cases, DVC stage `agent-eval`) | [Agent evaluation](agent/evaluation/README.md) |
| See manual scaling of the live cluster (commands, logs, screenshots) | [Scaling](#scaling), [full log and walkthrough](docs/scaling/README.md) |
| Version data and experiments, or reproduce an evaluation with DVC | [Data and experiment versioning](#data-and-experiment-versioning-dvc) |
| Run the GitHub App flow locally, or understand the review worker | [Agent: hosted analysis](agent/README.md#hosted-analysis), [Monitor](monitor/README.md) |
| Monitor dependencies for security advisories | [Security monitoring](monitor/SECURITY.md) |
| Read the evaluation results and system notes for the final report | [Report notes](docs/report-notes.md) |
| Look up the monitor-to-agent message format | [Change-event contract](contracts/README.md) |
| Find earlier designs and demonstrations | [Archive](docs/archive/README.md) |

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

## Hosted analysis: from an upstream release to a pull request

This is how Bridgewatch works in production. A repository connects by
installing the Bridgewatch GitHub App; nothing is added to the repository
itself.

```
install the App ─► webhook reads dependency files ─► subscription
                                                        │
new release (hourly monitor) ─┐                         ▼
repository connects ──────────┼─► review queued ─► review Job: agent on a fresh clone
push adds a watched package ──┤                         │
"Review now" on the dashboard ┘                         ▼
                      pull request with the fix  │  issue (can't decide)  │  nothing (not affected)
```

1. **Subscribe.** When the App is installed, the webhook reads the
   repository's dependency files (`requirements*.txt`, `pyproject.toml`,
   `package.json` and lock files) and subscribes it to the 20 watched packages
   it uses, recording their versions
   ([monitor README](monitor/README.md#notifying-subscribed-repositories)).
2. **Queue a review.** A review starts when the repository connects (one review
   of every package it is behind on), when a watched package releases (the
   hourly pipeline: monitor, ingest, worker), when a push adds a package that
   is already behind, or from the dashboard's **Review now** button (30-minute
   cooldown per repository). Connect and push reviews start their own
   Kubernetes Job within seconds.
3. **Review.** The worker mints a one-hour token for that repository alone,
   shallow-clones it and runs the Gemini agent. The agent's upstream tools read
   the release notes in the version range, diff the SDK's source between tags,
   query PyPI/npm and search the documentation index; its repository tools
   list, read and search the code. It proposes each edit through a tool that
   checks it immediately. The clone is read, never executed, and deleted.
4. **Report.** If the code is affected, the bot `bridgewatch-ac-215[bot]`
   opens (or updates) a pull request with the fix and the report; Bridgewatch
   never merges. If the agent can't decide (for example, a yanked release), it
   opens an issue. If the code is not affected, nothing is posted; the result
   is shown on the repository's dashboard page.

Details: [agent README](agent/README.md#how-a-review-works),
[agent evaluation and results](agent/evaluation/README.md#results), and the
production manifests under [Production deployment](#production-deployment-gke).
The local recipe without Google Cloud is in the
[agent README](agent/README.md#try-hosted-analysis-without-google-cloud).

Design, architecture, API contract and test strategy are in the
[Milestone 4 design document](docs/milestone4.md); see also the
[testing guide](docs/TESTING.md), the
[retrieval stress benchmark](data/rag-stress/README.md), and the
[GitHub integration](integrations/github/README.md).

## Production deployment (GKE)

The live system at [bridgewatch.dev](https://bridgewatch.dev) runs on a GKE
Autopilot cluster in project `bridgewatch-511901`:

| Piece | Where it is defined |
| --- | --- |
| Cluster, Artifact Registry, service accounts and Workload Identity, state bucket, budget alert, CD's Workload Identity Federation | [infra/__main__.py](infra/__main__.py) (Pulumi; state in GCS, encrypted with Cloud KMS) |
| Namespace | [k8s/namespace.yaml](k8s/namespace.yaml) |
| GitHub App webhook (subscriptions, review Jobs) | [k8s/webhook.yaml](k8s/webhook.yaml) |
| Hourly pipeline: monitor, ingest, worker | [k8s/pipeline.yaml](k8s/pipeline.yaml) |
| Backend API (with Cloud SQL proxy) | [k8s/api.yaml](k8s/api.yaml) |
| Dashboard (2 replicas, PodDisruptionBudget) | [k8s/dashboard.yaml](k8s/dashboard.yaml) |
| HTTPS entrance and certificate | [k8s/ingress.yaml](k8s/ingress.yaml) |
| Build, roll out and verify on every merge to `main` | [.github/workflows/deploy.yml](.github/workflows/deploy.yml) |

Cloud SQL (`bridgewatch-pg`) runs continuously because production search and
ingestion depend on it; it is billed while running. See [AGENTS.md](AGENTS.md)
before running anything against it.

### Scaling

On 2026-12-15 we scaled the dashboard Deployment on the live cluster from 2
replicas to 5 under load and back to 2
([deploy/scaling-demo.sh](deploy/scaling-demo.sh)). The dashboard is stateless,
so its copies are interchangeable.

```bash
kubectl -n bridgewatch get deployment dashboard                  # 2/2 ready
kubectl -n bridgewatch scale deployment dashboard --replicas=5   # 3 new pods
kubectl -n bridgewatch rollout status deployment dashboard       # 5/5 available after 13 s
seq 600 | xargs -P 30 curl -s -o /dev/null -w '%{http_code}\n' https://bridgewatch.dev/   # 600 x 200
kubectl -n bridgewatch scale deployment dashboard --replicas=2   # 3 pods terminated, site still 200
kubectl -n bridgewatch get events --sort-by=.lastTimestamp       # "Scaled up ... from 2 to 5", "from 5 to 2"
```

The new pods passed their readiness checks and joined the load balancer before
receiving traffic; on scale-down the three newest pods were removed and the two
original ones kept serving.

![Scaling up: three new dashboard pods start next to the two existing ones and become ready.](docs/scaling/scale-up.png)

![Scaling down: the three added pods terminate while the two original pods keep serving.](docs/scaling/scale-down.png)

The full log, with every command, its output and timestamps, and a step-by-step
account of what Kubernetes did, are in [docs/scaling](docs/scaling/README.md).

## Data and experiment versioning (DVC)

DVC versions the data and evaluation results that are too large or too
generated for Git. Git stores small pointer files, [dvc.yaml](dvc.yaml) (the
pipeline), [params.yaml](params.yaml) (its parameters) and `dvc.lock` (the exact
inputs and outputs of the last run); the bytes live in the remote
`gs://bridgewatch-511901-bridgewatch-docs/dvc` ([.dvc/config](.dvc/config)).

| What | DVC object | Documentation |
| --- | --- | --- |
| Frozen documentation corpus for retrieval evaluation | `data/rag-eval/corpus.dvc` | [data/rag-eval](data/rag-eval/README.md) |
| Retrieval evaluation (labeled queries, vector vs hybrid search; DVCLive metrics) | stage `evaluate`, parameters `retrieval`, `evaluation` | [Milestone 3 reproduction](#reproduce-tracked-evaluation), [runbook](docs/RUNBOOK.md#evaluate-and-track-runs) |
| Agent evaluation (19 labeled cases, full agent vs model only, tests in Docker) | stage `agent-eval`, parameters `agent_eval` | [agent/evaluation](agent/evaluation/README.md#with-dvc), [results](agent/evaluation/README.md#results) |

The everyday commands:

```bash
dvc pull data/rag-eval/corpus.dvc                 # fetch the frozen corpus
dvc repro agent-eval                              # rerun a stage when its inputs changed
dvc exp run agent-eval -S agent_eval.repeats=3    # an experiment with a changed parameter
dvc exp show                                      # compare experiments' parameters and metrics
dvc push agent-eval                               # store the stage's outputs in the remote
```

`dvc repro` reruns a stage only when one of its dependencies (code, cases,
data) or parameters changed since `dvc.lock` was written. Name the stage: a bare
`dvc exp run` runs every stage, including the retrieval evaluation, which needs
the corpus and Cloud SQL.

## Repository map

| Path | Purpose |
| --- | --- |
| `dashboard/` | React/Vite dashboard: connected repositories, reviews (report and fix), security findings |
| [rag/](rag/README.md) | FastAPI, ingestion, chunking, vector/hybrid retrieval, and evaluation |
| [monitor/](monitor/README.md) | GitHub App webhook and subscriptions, upstream change detection, manifests, and polling |
| [agent/](agent/README.md) | Gemini agent, its upstream and repository tools, and the review worker that opens pull requests |
| [agent/evaluation/](agent/evaluation/README.md) | Labeled agent evaluation cases and harness |
| `pipelines/` | Managed Vertex workflow and packaging commands |
| [k8s/](k8s/) | Production Kubernetes manifests (webhook, hourly pipeline, API, dashboard, Ingress) |
| [infra/](infra/__main__.py) | Pulumi program: GKE cluster, registry, identities, state bucket, budget, CD federation |
| `.github/workflows/` | [CI](.github/workflows/ci.yml) (tests, 70% coverage gate, Kubernetes gate) and [CD](.github/workflows/deploy.yml) (build, roll out, verify) |
| `deploy/` | Cloud SQL wrapper, Cloud Run scripts, and the earlier [Kubernetes release](deploy/k8s/README.md) tested by CI's kind job |
| [data/rag-eval/](data/rag-eval/README.md) | Frozen DVC corpus and labeled evaluation queries |
| [contracts/](contracts/README.md) | Monitor-to-agent change-event schema |
| [examples/](examples/README.md) | Illustrative repositories and investigation reports |
| `docs/` | [Runbook](docs/RUNBOOK.md), [testing](docs/TESTING.md), [Kubernetes](docs/kubernetes.md), [architecture](docs/internal/architecture.md) and [API](docs/internal/backend-api.md) references, evidence, [report notes](docs/report-notes.md) and [historical material](docs/archive/README.md) |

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