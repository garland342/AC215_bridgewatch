# Milestone 4 application design and handoff

## User flow

A maintainer uploads a ZIP and runs the investigation automatically or one step at a time. The dashboard shows each package's declared version, newest indexed version, generated query and cited passages. The credentialed agent can inspect call sites and stream a recommendation. An evidence gap can produce an insufficient-evidence verdict. The separate security view displays monitor reports. Package extraction, search and agent analysis have independent progress and error states.

The earlier mockups show the intended [connection screen](archive/mockup/1-connect.png), [change list](archive/mockup/3-changes.png) and [investigation detail](archive/mockup/4-detail.png). The screenshot below shows the implemented desktop dashboard after a real upload, package extraction and API search with the local BGE model and MiniLM reranker. It was captured with FastAPI, PostgreSQL and the Vite proxy running locally.

![Actual dashboard search with retrieved release notes and source links](evidence/milestone4/dashboard-search.png)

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
| Agent | `agent/` owns Gemini calls, read-only repository inspection, follow-up searches and a structured update, keep or insufficient-evidence verdict. Citation checks can detect a missing or unseen source. Whether a cited passage entails the claim still needs human evaluation. |

## API contract

| Method and endpoint | Input | Output |
| --- | --- | --- |
| POST `/repos` | Multipart repository ZIP | Repository ID and file count |
| GET `/repos/{id}/dependencies` | Uploaded repository ID | Normalized packages, constraints, versions and queries |
| POST `/search` | Query, limit, optional package/ecosystem, provider, source type, version, commit and cosine cutoff | Ranked passages with source, revision, chunk position and ranking diagnostics |
| POST `/analyze` on the agent service | Repository ID and dependency evidence | NDJSON stream of progress and verdicts |
| GET `/security/reports/{id}` | Repository ID | Stored findings and scan freshness |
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

## Team handoff before submission

| Area | Evidence or outstanding work |
| --- | --- |
| RAG and native integration | The local CPU retrieval path, version filters, byte-verified upstream sources, browser screenshot and benchmark are implemented. App installation in an external repository and delivery of an upstream dispatch require a published action revision and a configured sender. |
| Agent and product | Verify a full credentialed Gemini session with independently reviewed expected call sites, recommendations and source entailment. The CPU demo runs Analyze with Qwen via Ollama and checks the structured result in the desktop browser test. The agent accepts at most 100 dependencies per analysis request. Several repository types and lockfile-resolved versions still need parser coverage. |
| Frontend and ops | Review a clean-machine Compose startup and the full remote CI run. Capture the complete streaming agent demo once model access is available. Decide how uploaded private documentation will be authorized and isolated before serving multiple repositories from one hosted backend. |
| Submission | The team owns the final `milestone4` branch, green GitHub run, full commit hash on Canvas by 10 PM ET December 1, and 15-minute TF presentation. Include a walkthrough of an unsupported question alongside a successful search. |
