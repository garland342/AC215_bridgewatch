# Milestone 4 application design and handoff

> **Milestone 4 snapshot (2026-11-30).** Kept as the design record for that milestone. Since then: repositories connect through the GitHub App instead of ZIP upload or `subscribe`; reviews open pull requests (issues only when the agent can't decide); the dashboard's main page is Repositories, with repository and review pages; the system runs on GKE Autopilot (`k8s/`, Pulumi in `infra/`, CD in `.github/workflows/deploy.yml`) rather than Cloud Run; coverage is gated at 70%; and agent quality is measured in [agent/evaluation](../agent/evaluation/README.md). See the [README](../README.md) for the current system.

## User flow

A maintainer uploads a ZIP and runs the investigation automatically or one step at a time. The dashboard shows each package's declared version, newest indexed version, generated query and cited passages. The credentialed agent can inspect call sites and stream a recommendation. An evidence gap can produce an insufficient-evidence verdict. The separate security view displays monitor reports. Package extraction, search and agent analysis have independent progress and error states.

**Why a workflow rather than a chat box.** BridgeWatch answers one question per repository and dependency, "is upgrading safe, and what must change?", so the interface is an upload-and-results workflow instead of free-form chat. The elements of an LLM chat interface are all present in it: the generated question for each dependency is the prompt, the agent's tool calls and progress stream into the page as they happen, retrieved passages are shown with links to their pinned sources, and the final answer is a structured verdict whose evidence must cite passages the agent actually retrieved.

The earlier mockups show the intended [connection screen](archive/mockup/1-connect.png), [change list](archive/mockup/3-changes.png) and [investigation detail](archive/mockup/4-detail.png). The screenshot below shows the implemented desktop dashboard after a real upload, package extraction and API search with the local BGE model and MiniLM reranker. It was captured with FastAPI, PostgreSQL and the Vite proxy running locally.

![Actual dashboard search with retrieved release notes and source links](evidence/milestone4/dashboard-search.png)

### Primary user flow, step by step

Captured on 2026-11-30 from a clean start of the documented demo (`docker compose -f compose.demo.yaml up --build -d dashboard`), driven in Chromium at 1440×1000 against the real services: FastAPI, pgvector with BGE embeddings, and the agent API with Qwen 2.5 (0.5B) through Ollama. The uploaded repository is [`examples/ex-repo.zip`](../examples/README.md), a sample app pinned to `openai==3.36.1`.

1. **Upload.** Choose Auto (every step runs after upload) or Iterative (one button per step). Service health is shown at the top. [Screenshot](evidence/milestone4/flow/01-upload.png)
2. **Extract.** `GET /repos/{id}/dependencies` finds `openai` 3.36.1 in `requirements.txt`, the newest indexed version (3.49.0, marked *newer*) and the generated question. [Screenshot](evidence/milestone4/flow/02-extract.png)
3. **Search, then Analyze.** Each question goes to `POST /search`; the five passages carry their release, SDK version and a `source` link. Analyze streams the agent's progress: a *Running* badge, a progress bar, a Stop button, each tool call as it happens, and a placeholder until the recommendation arrives.

   ![Analysis running: streamed agent activity and a pending recommendation](evidence/milestone4/flow/04-analyze-running.png)

4. **Recommendation.** The verdict per dependency, with confidence, rationale and the full report. In this run the small CPU model did not cite its sources, so the server's citation check downgraded its answer to *Insufficient evidence* rather than show an unsupported recommendation. The demo corpus holds only the 3.36.1 and 3.49.0 release notes, not the 3.37.0 release whose breaking change affects this app, so this run demonstrates the pipeline and its safeguards, not a correct migration finding. [Screenshot](evidence/milestone4/flow/05-recommendation.png)

Empty and error states:

| State | What the user sees | Screenshot |
| --- | --- | --- |
| A dependency no source covers | *not monitored* instead of a latest version, and after search: "BridgeWatch doesn't monitor requests yet, so there is no documentation to search." | [06-empty-unmonitored.png](evidence/milestone4/flow/06-empty-unmonitored.png) |
| An upload that is not an archive | "notes.txt is not a .zip or tar archive." The server logs the technical detail without exposing storage paths. | [07-error-upload.png](evidence/milestone4/flow/07-error-upload.png) |

### Second flow: an upstream release reaches a subscribed repository

The first flow starts from an uploaded snapshot. BridgeWatch can also follow a GitHub repository and analyze it whenever one of its dependencies releases, with nothing to install or configure in that repository ("hosted analysis"):

1. **Subscribe.** `bridgewatch-monitor subscribe owner/repo` reads the repository's dependency files on GitHub, matches its packages to monitored integrations through `monitor/sources.json`, and records the subscription with its pinned versions.
2. **Detect and match.** The hourly monitor records a new release (for example openai v3.60.0) with its pinned evidence. `notify` queues it for each subscriber that uses that integration and is not already on that version, as a change event envelope ([contract](../contracts/README.md)) in the monitor's outbox.
3. **Analyze.** The worker shallow-clones the repository at its latest commit and runs the same agent as the dashboard on it: the pinned version first, every release in between, the affected call sites as exact `path:line`, and citations to the pinned release notes. The clone is read, never executed, and deleted after the run.
4. **Report.** The verdict is posted as a GitHub issue on the repository, updated rather than duplicated if the same change is analyzed again, and listed on the dashboard's **Subscriptions** page.

![Subscriptions page: a subscribed repository, its integration and delivery, and a link to the issue reporting openai v3.60.0](evidence/milestone4/flow/08-subscriptions.png)

Two real runs on 2026-11-30, both for the openai v3.60.0 change event: [issue #25](https://github.com/garland342/AC215_bridgewatch/issues/25) on this repository (the sample app in `examples/`), and an issue on a second, private repository written independently as a test. In both, the agent found the breaking change in an intermediate release (3.37.0) rather than in v3.60.0 itself; in the second, it traced the changed field into helper functions and correctly ruled out a same-named field on a different object. Both runs used local search with the monitor's recorded release notes and Gemini through an API key, because the project's Google Cloud services were unavailable (see [limitations](#status-at-submission-and-known-limitations)).

## Architecture and data flow

```mermaid
flowchart LR
  GH[Upstream documentation and releases] --> Source[Monitor or GitHub Action]
  Source --> Raw[Versioned manifest and raw bytes]
  Internal[Curated internal documents] --> Ingest
  Raw --> Ingest[Format parsing and chunking]
  Ingest --> Embed[Vertex or local BGE embeddings]
  Embed --> PG[(PostgreSQL and pgvector)]
  ZIP[Repository ZIP] --> API[FastAPI]
  API --> Files[(Repository files)]
  Files --> Deps[Dependency parser]
  Deps --> UI[React dashboard]
  UI --> Search[FastAPI search]
  Search --> PG
  PG --> Search
  Search --> UI
  UI --> Agent[Gemini agent API]
  Agent --> Files
  Agent --> Search
  Agent --> UI
  Source --> Notify[Notify subscribed repositories]
  Notify --> Outbox[(Outbox of change events)]
  Outbox --> Worker[Hosted analysis worker]
  Worker --> Clone[(Shallow clone of the repository)]
  Worker --> Search
  Worker --> Issue[GitHub issue on the repository]
  Outbox --> Subs[GET /subscriptions]
  Subs --> UI
```

```mermaid
sequenceDiagram
  actor M as Maintainer
  participant U as React dashboard
  participant R as RAG API
  participant D as PostgreSQL
  participant A as Agent API
  M->>U: Upload repository ZIP
  U->>R: POST /repos
  R-->>U: Repository ID
  U->>R: GET /repos/{id}/dependencies
  R->>D: Look up newest indexed SDK versions
  R-->>U: Packages and generated queries
  loop Each declared dependency
    U->>R: POST /search with package and ecosystem
    R->>D: Search vector and keyword candidates
    R-->>U: Ranked cited chunks or empty results
  end
  opt Configured Gemini agent
    U->>A: POST /analyze with repository ID and evidence
    A->>R: Follow-up documentation searches
    A-->>U: Stream tool activity and final recommendation
  end
```

| Component | Implementation and boundary |
| --- | --- |
| Web | React, TypeScript and Vite in `dashboard/`. Production nginx proxies API and agent requests. |
| API and storage | FastAPI in `rag/src/bridgewatch_rag/main.py` stores uploaded files and owns search. PostgreSQL stores versioned documents, metadata, vectors and keyword indexes. |
| Data science | `rag/scripts/ingest.py` parses, versions and embeds documents. `retrieval.py` fuses lexical and vector ranks. The optional CPU cross-encoder reranks candidates. `rag/scripts/stress_retrieval.py` evaluates real retrieval on temporary tables. |
| Monitoring | `monitor/` polls registered upstreams and tracks changes. `integrations/github/` runs a repository-specific refresh. Its artifact contains byte hashes, commit pins and uncovered dependencies. |
| Hosted analysis | `monitor/` subscribes repositories from their dependency files (`subscribe`) and queues each relevant change (`notify`, outbox). `agent/src/bridgewatch_agent/hosted.py` clones each repository, runs the agent and reports a GitHub issue. The RAG API serves the subscriptions read-only to the dashboard. |
| Agent | `agent/` owns Gemini calls, read-only repository inspection, follow-up searches and a structured update, keep or insufficient-evidence verdict. Citation checks can detect a missing or unseen source. Whether a cited passage entails the claim still needs human evaluation. |

## Technical architecture

| Layer | Technologies |
| --- | --- |
| Frontend | React 19, TypeScript 6, Vite 8; served in production by nginx 1.27, which also proxies `/api` to the RAG API and `/agent` to the agent API |
| APIs | Python 3.12, FastAPI, Pydantic, Uvicorn; httpx for service-to-service calls; NDJSON streaming for agent progress |
| Storage | PostgreSQL 16 with pgvector (vectors, `tsvector` keyword indexes, versioned document metadata); Google Cloud Storage for raw upstream snapshots; a Docker volume for uploaded repositories |
| Models | Gemini through Vertex AI with the Agent Development Kit (agent, default `gemini-3.5-flash`); `gemini-embedding-001` embeddings in the cloud; for the credential-free demo, BGE (`bge-base-en-v1.5`) embeddings, the MS MARCO MiniLM cross-encoder and Qwen 2.5 through Ollama |
| Data and experiments | DVC with a GCS remote and DVCLive for versioned evaluation data and tracked runs; Kubeflow Pipelines on Vertex AI for the managed evaluation workflow |
| Upstream monitoring | A Python collector using the GitHub REST API with conditional requests, an append-only event log and a JSON Schema change event contract |
| Packaging and deployment | uv lockfiles per service; Docker and Docker Compose locally; Cloud Build, Artifact Registry and Cloud Run (authenticated RAG API); Kubernetes manifests validated on kind in CI |
| Quality | pytest, pytest-cov, ruff, Playwright, oxlint and `tsc`, run by GitHub Actions (see the [testing guide](TESTING.md)) |

Design patterns used across the services:

| Pattern | Where | Why |
| --- | --- | --- |
| Tool factories with closures | `agent/src/bridgewatch_agent/tools/` | The repository root and service URLs are bound by our code, so the model only supplies arguments such as a relative path or a query. |
| Dependency injection | FastAPI `Depends` in `rag/src/bridgewatch_rag/main.py` and `agent/src/bridgewatch_agent/server.py` | Database connections and embedders are opened and closed per request, and tests replace them with fakes through `dependency_overrides`. |
| Contract-first interfaces | `contracts/change_event.v1.schema.json`, the API models | Producer and consumer validate the same schema and examples; drift tests fail if code and schema diverge. |
| Append-only log with an idempotent ledger | `monitor/` events, `monitor/scripts/run-pipeline.sh` | Detected changes are never edited; a failed ingestion is retried next hour without duplicating work. |
| Hybrid retrieval with rank fusion | `rag/src/bridgewatch_rag/retrieval.py` | Vector and keyword candidates are merged with reciprocal rank fusion in one SQL statement, so exact identifiers and version numbers still rank. |
| Least privilege | Read-only agent tools, a SELECT-only serving role, authenticated Cloud Run | Each component can do only what its job requires; the agent holds no database credentials. |
| Untrusted input as data | Agent task messages, `search_documentation` results | Third-party text is delimited and labelled as data, and recommendations that cite unretrieved sources are downgraded. |
| Immutable, hash-pinned evidence | Manifests, snapshots, image digests | Every citation and deployment points at content that cannot change later. |
| Client layer and state hook | `dashboard/src/api.ts`, `dashboard/src/usePipeline.ts` | Components render state; HTTP calls and the extract → search → analyze sequence live in one place each. |

## Code organization

Each top-level folder has one responsibility. The three Python services are independent uv projects, each with its own lockfile, Dockerfile, tests and README, so they build, test and deploy separately.

| Concern | Folders | Contents |
| --- | --- | --- |
| **Frontend** | `dashboard/` | React application (`src/`), nginx configuration, Playwright tests (`tests/`) |
| **Backend** | `rag/src/bridgewatch_rag/` | RAG API: uploads, dependency parsing, document parsing, search, security report serving, logging |
| | `agent/src/bridgewatch_agent/` | Agent API and CLI: ADK agent, read-only repository tools, documentation search tool, change event handling |
| | `monitor/src/bridgewatch_monitor/` | Upstream change detection, manifests, envelopes and the security monitor |
| **Data science** | `rag/scripts/` | Ingestion, chunking runs, evaluation, stress benchmark, cutoff calibration, corpus freezing |
| | `pipelines/` | Vertex AI evaluation pipeline definition and packaging |
| | `data/` | Versioned evaluation corpora and labelled questions (DVC pointers and catalogs) |
| | `monitor/analysis/` | Exploratory analysis of upstream release history |
| **Interfaces** | `contracts/` | Schemas and examples shared between services |
| **Operations** | `deploy/`, `.github/workflows/`, `compose*.yaml` | Cloud Run and Kubernetes deployment, CI, local orchestration |
| **Integrations** | `integrations/github/` | The GitHub Action that other repositories install |
| **Documentation** | `docs/`, `examples/` | Runbook, design documents, API reference, evidence, sample repositories |

Application code (`src/`) is kept separate from scripts and notebooks, which is also the boundary used for coverage.

## API contract

| Method and endpoint | Input | Output |
| --- | --- | --- |
| POST `/repos` | Multipart repository ZIP | Repository ID and file count |
| GET `/repos/{id}/dependencies` | Uploaded repository ID | Normalized packages, constraints, versions and queries |
| POST `/search` | Query, limit, optional package/ecosystem, provider, source type, version, commit and cosine cutoff | Ranked passages with source, revision, chunk position and ranking diagnostics |
| POST `/analyze` on the agent service | Repository ID and dependency evidence | NDJSON stream of progress and verdicts |
| GET `/security/reports/{id}` | Repository ID | Stored findings and scan freshness |
| GET `/subscriptions` | None | Subscribed repositories, their integrations and delivery, and links to their latest reported issues |
| GET `/health`, GET `/version` | None | Process health and serving configuration |

See the [endpoint reference](internal/backend-api.md), [runbook](RUNBOOK.md), [GitHub installation guide](../integrations/github/README.md) and [stress benchmark instructions](../data/rag-stress/README.md).

## Accuracy decisions

**Rank and evidence completeness.** The original four-document Gemini benchmark recorded 18/22 answerable questions at rank one and 22/22 by rank five. All four unanswerable cases returned passages. The expanded benchmark compares hybrid retrieval, package filtering and a trained cross-encoder under increasing interference. Compute complete-evidence@5 for questions requiring more than one source. A top-ranked relevant passage can still leave part of a question unanswered. [Recorded baseline](../rag/artifacts/evaluation/current/metrics.json) · [BEIR](https://arxiv.org/abs/2104.08663) · [MultiHop-RAG](https://arxiv.org/abs/2401.15391)

**Abstention.** Evaluate plausible out-of-corpus questions and positives together. Choose the cutoff on development data and report false accepts, positive coverage and full evidence recall on held-out cases. The cutoff applies to cosine similarity, including keyword-only candidates. RRF and cross-encoder scores have different scales. A threshold derived from BGE cannot establish a production threshold for Gemini. [SQuAD 2.0](https://aclanthology.org/P18-2124/)

**Visual documents.** HTML image alternative text, figure captions, table text and inline code can supply evidence today. For a chart whose answer is available only from the pixels, build a separately labeled set of page images and evaluate OCR and visual page retrieval before deploying either. ColPali and ViDoRe offer a research baseline for that comparison. [ColPali](https://arxiv.org/abs/2407.01449)

**Freshness.** Exact SDK/API version and commit filters can select archived evidence. Query each side of a migration and retain all necessary citations. The native Action refreshes mapped upstream files on a six-hour poll or dispatch. A broad web search introduces source attribution and freshness questions. The current integration retrieves from named upstreams; an open-web discovery and ranking evaluation is separate.

## Test strategy and reproduction

The [testing guide](TESTING.md) explains the strategy, tools, each suite, the CI jobs, coverage and manual commands in full. In summary:

- RAG unit tests cover format handling, chunk boundaries, scoring, search requests, snapshot hashes and native refresh replay. Agent tests cover tool input and unsupported citations. The ordinary Python suites run without hosted model credentials.
- The pgvector CI job exercises real SQL for historical snapshots, current selection, cosine rejection and exact package scope. The dashboard suite covers desktop/mobile user flows with mocked backend responses. A separate browser test uploads the real sample ZIP, checks source links from the seeded API, then runs Analyze and verifies the final dependency recommendation.
- The CPU demo starts from [compose.demo.yaml](../compose.demo.yaml). The first run downloads model weights and dependencies. The credentialed agent uses the existing [agent setup](../agent/README.md). The stress benchmark reports retrieval quality and per-repository coverage independently of agent answer quality.
- GitHub Actions runs lint, builds and tests on pushes and pull requests. Each Python service enforces at least 50% coverage. The local demo/browser job builds the seeded stack. Local test results and the larger corpus comparison are in the [measurement record](evidence/milestone4/README.md).

```bash
(cd rag && uv run --locked pytest --cov --cov-report=term)
(cd agent && uv run --locked pytest --cov --cov-report=term)
(cd monitor && uv run --locked pytest --cov --cov-report=term)
# Point the PG environment at a scratch database initialized with rag/sql/schema.sql.
(cd rag && uv run --locked pytest --live tests/test_database.py)
(cd dashboard && npm ci && npx playwright install chromium && npm run test:e2e)
docker compose -f compose.demo.yaml up -d --build dashboard
(cd dashboard && BRIDGEWATCH_DEMO_URL=http://localhost:8080 npx playwright test tests/live-rag.spec.ts --project desktop)
```

## Status at submission and known limitations

Verified on 2026-11-30 for the submitted commit:

| Area | Status |
| --- | --- |
| Local application | The credential-free demo (`compose.demo.yaml`) built and started from scratch, and the full flow (upload, extraction, search, streamed analysis, empty and error states) was exercised in a browser; see the [step-by-step screenshots](#primary-user-flow-step-by-step). |
| Continuous integration | Every job passed on the submitted commit: Python lint, tests and coverage gates; dashboard lint, build and browser tests; container builds and smoke test; SQL integration; the real dashboard-to-RAG browser test; and the Kubernetes release, gate and scaling job. The GKE deployment job is skipped until a cluster is configured. |
| Upstream change delivery | The monitor's `notify` delivered a real change (openai v3.60.0) to this repository as a `repository_dispatch`; the BridgeWatch workflow received the change event envelope and summarized it in its run. |
| Hosted analysis | End to end on two real GitHub repositories (one private): automatic subscription from dependency files, delivery of the change, a fresh clone of the latest commit, the agent's verdict with exact line citations, and a GitHub issue opened and later updated in place. Search and the model ran locally (see below). |

Known limitations:

- **Hosted Gemini path.** The team's GCP project currently has billing suspended, so Cloud SQL, Vertex AI and the authenticated Cloud Run API from Milestone 3 are unavailable. Everything above runs without cloud credentials; the credentialed Gemini session with independently reviewed call sites, recommendations and source entailment remains to be repeated once billing is restored.
- **Model capacity, and why production needs Vertex AI.** Without the GCP project, the hosted runs reached Gemini through a free Google AI Studio API key. That tier has the lowest priority when demand is high, and during a live run on 2026-11-30 the model answered `503 UNAVAILABLE: This model is currently experiencing high demand`. The agent now retries every model call on 429 and 5xx responses with exponential backoff and jitter, falls back to a second model (e.g. `gemini-pro-latest`) if the first is still unavailable, and the hosted worker leaves the change queued for the next run only if every model is busy. Those measures make a spike a delay rather than a failure, but they do not create capacity: a production deployment should call Gemini through Vertex AI in the team's billed project, with its own quota and a service account (and provisioned throughput only if needed at scale). That move depends on restoring billing, the same blocker as Cloud SQL and Cloud Run.
- **Agent quality is not yet measured.** The retrieval benchmarks measure search, not whether a verdict, its call sites and its citations are correct. The citation check catches unsupported sources but not whether a cited passage entails the claim; a labelled agent evaluation set is the next measurement.
- **Demo model and corpus.** The CPU demo uses a 0.5B-parameter Qwen model and a two-release corpus (openai 3.36.1 and 3.49.0). It demonstrates the pipeline and its safeguards (an uncited answer is downgraded to insufficient evidence), not migration accuracy.
- **Repository input.** Repositories are uploaded as ZIP snapshots. The dependency parser reads `requirements*.txt`, `pyproject.toml` and `package.json`, not lockfiles or `setup.py`, and one analysis request accepts at most 100 dependencies. Authorizing and isolating private documentation per repository on a shared hosted backend is not designed yet.
- **GitHub Action.** Installing the documentation-refresh action in another repository requires a published action revision.
- **Hosted analysis access.** Subscriptions are recorded in a file in the monitor's data folder (`monitor/data/subscribers.json`, gitignored runtime data) and repositories are reached with a personal access token, which only reaches repositories its owner can access. A GitHub App (installation as consent, short-lived per-repository tokens, reports from a bot identity, subscriptions kept current by push webhooks) replaces both. The worker and monitor run on a laptop for now; in the cloud the outbox becomes a queue.

Work continuing after this milestone: the GitHub App, so repositories are connected by installing BridgeWatch; running the monitor and the analysis worker in the cloud; proposing fixes as pull requests that the repository's own CI then tests; and a labelled evaluation of the agent's verdicts.
