# Bridgewatch

Bridgewatch investigates API and SDK upgrades using upstream change detection,
versioned documentation retrieval, and a Gemini agent.

**In production** ([bridgewatch.dev](https://bridgewatch.dev)), Bridgewatch is a
GitHub App. Installing it on a repository subscribes the repository to the
packages it uses. When a watched SDK releases, or when the repository connects
or adds a package, a Gemini agent reviews the repository and opens a pull
request with the fix when the code is affected (an issue when it can't decide;
nothing when it is not affected). It runs on GKE Autopilot, built with Pulumi
and deployed by GitHub Actions; see [How it works](#how-it-works-from-an-upstream-release-to-a-pull-request)
and [Production deployment](#production-deployment-gke).

Everything also runs on a laptop: a credential-free local demo needs only
Docker ([Local development](#local-development)).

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
| Edit the course blog post (Quarto, with its images) | [docs/blog](docs/blog/README.md) |
| Look up the monitor-to-agent message format | [Change-event contract](contracts/README.md) |
| Find earlier designs and demonstrations | [Archive](docs/archive/README.md) |

## Prerequisites

| What | Needed for | Version |
| --- | --- | --- |
| [Docker Desktop](https://www.docker.com/products/docker-desktop/) | The local demo and stack, building images | Any recent version (Compose v2) |
| [uv](https://docs.astral.sh/uv/) | Python services (`rag`, `agent`, `monitor`), tests, Pulumi's program | Python 3.12+ (uv installs it) |
| [Node.js](https://nodejs.org/) | Dashboard development and its tests | 22 or newer |
| [Google Cloud CLI](https://cloud.google.com/sdk/docs/install) with `gke-gcloud-auth-plugin`, and `kubectl` | Production: build/push images, reach the cluster | Current |
| [Pulumi](https://www.pulumi.com/docs/install/) | Production: create the cloud infrastructure | 3.x |
| [DVC](https://dvc.org/) (`uvx --from 'dvc[gs]' dvc`) | Pulling data, reproducing evaluations | 3.x |

Accounts: the local demo needs none. The full local stack and production need
a billed Google Cloud project with Vertex AI, and production also needs a
registered GitHub App and a domain name. Configuration lives in `.env`, created
from [.env.example](.env.example); never commit it.

## Using Bridgewatch

Bridgewatch is used from GitHub; nothing is added to your repository.

1. **Install the App.** Open [bridgewatch.dev](https://bridgewatch.dev) and
   choose **Connect a repository** (or go to
   [github.com/apps/bridgewatch-ac-215](https://github.com/apps/bridgewatch-ac-215)),
   and select the repositories to watch. Bridgewatch reads their dependency
   files (`requirements*.txt`, `pyproject.toml`, `package.json` and lock files)
   and subscribes each one to the watched packages it uses: SDKs such as
   `openai`, `anthropic`, `stripe`, `twilio`, `google-genai`, and libraries
   such as `pydantic`, `httpx`, `requests`, `fastapi` and `axios` (the full
   list is under **Supported packages** on the dashboard).
2. **Get a first review.** Within seconds of connecting, Bridgewatch reviews
   every watched package the repository is behind on. If an upgrade breaks
   your code, the bot `bridgewatch-ac-215[bot]` opens a pull request that bumps
   the versions and fixes the affected code, with a report explaining each
   change and its evidence. You review and merge it; Bridgewatch never merges.
3. **Stay current.** From then on, each new release of a watched package, and
   each push that adds a watched package, gets the same review.

What you can get back:

| Outcome | When | Where |
| --- | --- | --- |
| Pull request | The upgrade affects your code and the agent made the fix | Your repository's pull requests; report and diff also on the dashboard |
| Issue | The agent can't make a safe fix (e.g. a yanked release, or a change that needs a decision) | Your repository's issues |
| Nothing posted | Your code is not affected | The review is still listed on the dashboard |
| Draft pull request (security) | A watched package's version has a confirmed high or critical, or known-exploited, vulnerability with a fixed release | Your repository's pull requests; the finding is on the dashboard's Security page |

**Example.** On connecting
[bridgewatch-meeting-notes](https://github.com/onyinyeokonkwo3/bridgewatch-meeting-notes),
a small Flask app pinned to `httpx 0.27.2` and `pydantic 1.10.13`, Bridgewatch
opened [pull request #1](https://github.com/onyinyeokonkwo3/bridgewatch-meeting-notes/pull/1):
"httpx 0.27.2 → 0.29.0, pydantic 1.10.13 → 2.14.4". It migrates the code to the
new APIs across four files, and the repository's own test suite passes on it.

**On-demand reviews.** Press **Review now** on a repository's dashboard page,
or comment `/bridgewatch review` on any issue or pull request in the repository
(collaborators with write access only). Either re-reads the dependency files
and reviews everything that is behind, at most once per 30 minutes per
repository.

**The dashboard** ([bridgewatch.dev](https://bridgewatch.dev)):

- **Repositories:** connected repositories, their watched packages and
  versions, and the supported packages.
- **A repository:** its reviews (running, done, posted pull request or issue).
- **A review:** the agent's full report and the proposed diff.
- **Security:** vulnerability findings for each connected repository's
  dependencies, rescanned every five minutes against CVE, OSV, GitHub
  advisories and CISA KEV ([monitor/SECURITY.md](monitor/SECURITY.md)).

The backend's HTTP API (documentation search, subscriptions, repositories and
reviews) is documented in the [API reference](docs/internal/backend-api.md),
for example:

```bash
curl -s https://bridgewatch.dev/api/search -H 'Content-Type: application/json' \
  -d '{"query":"How do I create a chat completion?","provider":"openai","limit":3}'
```

## How it works: from an upstream release to a pull request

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

## Local development

### Credential-free demo

Start the dashboard, a seeded local pgvector database, a CPU retrieval API and
a local agent with one command. On first use the containers download the
public embedding, reranking and Qwen models. No GCP account or `.env` is needed.

```bash
docker compose -f compose.demo.yaml up --build -d dashboard
```

Open [the upload page](http://localhost:8080/#/upload) (the pre-GitHub App flow),
choose **Iterative**, upload `examples/ex-repo.zip`, then run **Extract**,
**Search** and **Analyze**. Expand the package to read its cited release notes.
The demo corpus holds the published OpenAI Python release notes for 3.36.1 and
3.49.0; the local API's [OpenAPI documentation](http://localhost:8000/docs)
lists every endpoint.

### Full stack with cloud search and the Gemini agent

Copy `.env.example` to `.env`, configure it for the team's GCP project, and
sign in with both `gcloud auth login` and `gcloud auth application-default login`:

```bash
docker compose -f compose.yaml -f compose.search.yaml --profile agent up --build -d rag dashboard agent-api
```

The dashboard is at http://localhost:8080, the backend API at
http://localhost:8000 and the agent API at http://localhost:8001. The agent
uses Gemini on Vertex AI ([agent README](agent/README.md)).

### The GitHub App flow and the tests

- Run the webhook, monitor and review worker on a laptop:
  [agent README: try hosted analysis](agent/README.md#try-hosted-analysis-without-google-cloud)
  and the [monitor README](monitor/README.md#github-app-subscriptions).
- Run the tests (each service has its own suite, with a 70% coverage gate):
  `cd rag && uv run pytest` (likewise `agent`, `monitor`), and
  `cd dashboard && npm ci && npm run test:e2e`. Everything, including what CI runs on
  each pull request, is in [docs/TESTING.md](docs/TESTING.md).
- More recipes (ingestion, evaluation, logs): the [runbook](docs/RUNBOOK.md).

## Production deployment (GKE)

The live system at [bridgewatch.dev](https://bridgewatch.dev) runs on a GKE
Autopilot cluster in project `bridgewatch-511901`.

### Deploy from scratch

These steps recreate production in a new Google Cloud project. The live
deployment uses project `bridgewatch-511901`, region `us-east1`.

1. **Bootstrap Pulumi.** Create a versioned GCS bucket for Pulumi's state and a
   Cloud KMS key for its secrets (Pulumi can't create the bucket it stores
   itself in), then point [infra/Pulumi.yaml](infra/Pulumi.yaml)'s `backend`
   and the stack's `secretsprovider` at them.
2. **Create the infrastructure.** Set the stack's `gcp:project`, `gcp:region`
   and `bridgewatch-infra:billingAccount`, then:

   ```bash
   cd infra && uv sync && pulumi preview && pulumi up
   ```

   This creates the GKE Autopilot cluster, the Artifact Registry repository,
   the service accounts and their Workload Identity bindings, the state bucket,
   the budget alert and the GitHub Actions trust for CD.
3. **Database.** Create a Cloud SQL for PostgreSQL instance with `pgvector`
   and apply [rag/sql/schema.sql](rag/sql/schema.sql). (Production reuses the
   Milestone 3 instance `bridgewatch-pg`.)
4. **GitHub App.** Register a GitHub App with webhook URL
   `https://<your-domain>/webhook` and a webhook secret; repository
   permissions Contents, Pull requests and Issues (read and write); events
   installation, push and issue comment. Put its ID and slug in
   [k8s/webhook.yaml](k8s/webhook.yaml), [k8s/pipeline.yaml](k8s/pipeline.yaml)
   and [k8s/api.yaml](k8s/api.yaml).
5. **Secrets.** Connect to the cluster and create the four Secrets the
   manifests read (values never go in Git):

   ```bash
   gcloud container clusters get-credentials bridgewatch --location us-east1 --project <project>
   kubectl apply -f k8s/namespace.yaml
   kubectl -n bridgewatch create secret generic api-db --from-literal=PGPASSWORD=<database password>
   kubectl -n bridgewatch create secret generic webhook-github-app \
     --from-file=BRIDGEWATCH_APP_PRIVATE_KEY=<app-key.pem> \
     --from-literal=BRIDGEWATCH_APP_WEBHOOK_SECRET=<webhook secret>
   kubectl -n bridgewatch create secret generic pipeline-github-app \
     --from-file=BRIDGEWATCH_APP_PRIVATE_KEY=<app-key.pem>
   kubectl -n bridgewatch create secret generic pipeline-github \
     --from-literal=GITHUB_TOKEN=<read-only token for public repositories>
   ```

6. **Deploy.** Point the `env` block of [deploy.yml](.github/workflows/deploy.yml)
   at your project (the identity values come from `pulumi stack output`), then
   run **Actions → CD → Run workflow** on `main`. It builds and pushes the four
   images, applies `k8s/`, waits for the rollouts and checks the site.
   (Without CD: build and push each image with
   `docker buildx build --platform linux/amd64 -t <registry>/<service>:<tag> --push <service>`,
   set the tags in `k8s/*.yaml`, and `kubectl apply -f k8s/`.)
7. **Domain.** Point your domain's DNS `A` record at the Ingress's static IP
   (`kubectl -n bridgewatch get ingress`) and set the domain in
   [k8s/ingress.yaml](k8s/ingress.yaml). Google issues the HTTPS certificate
   once DNS resolves (up to an hour).

### Deploy a change

Merge a pull request into `main`. CI runs on the merged commit; when it passes,
CD builds the images tagged with the commit, rolls them out with
`kubectl apply -f k8s/`, waits for every Deployment and checks
[bridgewatch.dev](https://bridgewatch.dev). Day-to-day operations (logs,
running the pipeline by hand, Pulumi changes) are in the
[runbook](docs/RUNBOOK.md#operate-production-gke).

### What runs where

| Piece | Where it is defined |
| --- | --- |
| Cluster, Artifact Registry, service accounts and Workload Identity, state bucket, budget alert, CD's Workload Identity Federation | [infra/__main__.py](infra/__main__.py) (Pulumi; state in GCS, encrypted with Cloud KMS) |
| Namespace | [k8s/namespace.yaml](k8s/namespace.yaml) |
| GitHub App webhook (subscriptions, review Jobs) | [k8s/webhook.yaml](k8s/webhook.yaml) |
| Hourly pipeline: monitor, ingest, worker | [k8s/pipeline.yaml](k8s/pipeline.yaml) |
| Backend API (with Cloud SQL proxy) | [k8s/api.yaml](k8s/api.yaml) |
| Dashboard (2 replicas, PodDisruptionBudget) | [k8s/dashboard.yaml](k8s/dashboard.yaml) |
| HTTPS entrance and certificate | [k8s/ingress.yaml](k8s/ingress.yaml) |
| Security monitor: scans connected repositories every 5 minutes, queues security fixes for the hourly worker | [k8s/security.yaml](k8s/security.yaml) |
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
| Retrieval evaluation (labeled queries, vector vs hybrid search; DVCLive metrics) | stage `evaluate`, parameters `retrieval`, `evaluation` | [Milestone 3 reproduction](docs/evidence/milestone3/README.md#reproduce-tracked-evaluation), [runbook](docs/RUNBOOK.md#evaluate-and-track-runs) |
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

## Known issues and limitations

**The agent**

- **Fixes are not run before the pull request opens.** The agent reads the
  code but never executes it; the repository's own CI is the check. In
  testing, most fixes passed their repository's tests, but one Stripe upgrade
  on a demo repository did not. Running the tests in a sandbox first is the
  next step.
- **Evaluation is small.** 19 labeled cases, written by us, in Python only
  ([agent evaluation](agent/evaluation/README.md#results)). The full agent
  reached 100% decision accuracy and 97% correct fixes (18 cases, 3 runs each), but a
  small, hand-made set overstates real-world accuracy.
- **Evidence-limited.** The agent is only as good as the release notes,
  source diffs and documents it can read; changes that are only visible at
  runtime are the hardest (see the Pydantic case and the migration-guide
  experiment in the evaluation).
- **Model availability.** Reviews use Gemini on Vertex AI with a fallback
  model; a review fails (and can be retried with **Review now**) if both are
  unavailable.

**Coverage**

- PyPI and npm packages only, and only the watched packages listed on the
  dashboard; other dependencies are ignored. Dependencies are read from
  Python and JavaScript manifest and lock files only.
- New releases are detected by an hourly poll, so a review can start up to
  an hour after a release.
- Large API specifications (e.g. GitHub's OpenAPI description) take a long
  time to chunk and embed, so they are ingested selectively.

**Operations**

- **Public dashboard.** Anyone can open [bridgewatch.dev](https://bridgewatch.dev)
  and press **Review now** (limited to once per 30 minutes per repository).
  In a real deployment it would sit behind a login for the team.
- **Shared state is files in a bucket.** Subscriptions, the review queue and
  review records are JSON files in Cloud Storage, each with one writer. A
  database table would be the robust design at larger scale.
- **Brief errors during a rollout** are possible while pods are replaced.
- **The ZIP upload flow is local only;** in production, repositories connect
  through the GitHub App.
- **Cost.** The Cloud SQL instance runs continuously and is the main fixed
  cost; a $50/month budget alert covers the project.

## Repository map

| Path | Purpose |
| --- | --- |
| `dashboard/` | React/Vite dashboard: connected repositories, reviews (report and fix), security findings |
| [rag/](rag/README.md) | FastAPI, ingestion, chunking, vector/hybrid retrieval, and evaluation |
| [monitor/](monitor/README.md) | GitHub App webhook and subscriptions, upstream change detection, manifests, and polling |
| [agent/](agent/README.md) | Gemini agent, its upstream and repository tools, and the review worker that opens pull requests |
| [agent/evaluation/](agent/evaluation/README.md) | Labeled agent evaluation cases and harness |
| `pipelines/` | Managed Vertex workflow and packaging commands |
| [k8s/](k8s/) | Production Kubernetes manifests (webhook, hourly pipeline, API, dashboard, security monitor, Ingress) |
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

## Project history

Bridgewatch was built over four milestones. The earlier designs and their
evidence are kept for reference: [Milestone 2 notes](docs/archive/milestone2.md),
[Milestone 3 evidence and reproduction](docs/evidence/milestone3/README.md)
(Vertex AI pipeline, Cloud Run API, DVC/DVCLive retrieval evaluation),
[Milestone 4 design](docs/milestone4.md) and [evidence](docs/evidence/milestone4/README.md),
the [wireframes](docs/archive/mockup/README.md), the
[project proposal](docs/archive/project-proposal.pdf), and the
[archive](docs/archive/README.md).
