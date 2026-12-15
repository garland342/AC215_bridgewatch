# Testing

How BridgeWatch is tested: the strategy, the tools, what each suite covers,
how CI runs it, and how to reproduce every result locally. Commands run from
the repository root unless a step says otherwise.

[Strategy](#strategy) · [Tools](#tools) · [Unit tests](#unit-tests) ·
[Integration tests](#integration-tests) · [System tests](#system-and-end-to-end-tests) ·
[Coverage](#coverage) · [CI](#continuous-integration) ·
[Run manually](#run-the-tests-manually) · [Known gaps](#known-gaps)

## Strategy

Tests are layered so most of them are fast, deterministic and free:

| Level | What it proves | Needs |
| --- | --- | --- |
| **Unit** | One module or function behaves correctly, including error paths | Nothing: no network, cloud credentials or database |
| **Integration** | Two or more real components work together (SQL against real pgvector, services inside their built containers, the dashboard behind its nginx proxy) | Docker or a Postgres service |
| **System / end-to-end** | A user flow works through the whole stack: browser → dashboard → API → database → agent | Docker Compose or a Kubernetes cluster; CPU models only |

Principles the suites follow:

- **Offline by default.** External services are replaced with fakes:
  `httpx.MockTransport` for HTTP, FastAPI `dependency_overrides` for the
  database and embedder, recorded GitHub fixtures for the monitor, and
  Playwright route mocks for the dashboard. The ordinary suites never call
  Vertex AI, Gemini, GitHub or Cloud SQL.
- **Live tests are opt-in.** Tests that need Cloud SQL or real embeddings
  carry the `live` marker and are skipped unless pytest is given `--live`
  ([rag/tests/conftest.py](../rag/tests/conftest.py)).
- **Credential-free system tests.** The end-to-end jobs use local CPU models
  (BGE embeddings, a MiniLM reranker, Qwen through Ollama), so CI exercises the
  full flow without cloud access.
- **Contracts are tested from both sides.** The monitor → agent change event
  schema ([contracts/](../contracts/README.md)) is validated by producer and
  consumer tests against the same example files, and drift guards fail if the
  code's fields stop matching the schema.
- **Security behaviour is tested as behaviour.** Path traversal, symlink
  escape, secret files, prompt injection in third-party text, and citations of
  passages the agent never retrieved are all regression tests.

## Tools

| Tool | Used for |
| --- | --- |
| [pytest](https://docs.pytest.org/) | All Python unit and integration tests (rag, agent, monitor, pipelines, deploy) |
| [pytest-cov](https://pytest-cov.readthedocs.io/) / coverage.py | Line and branch coverage, XML/JSON reports |
| [ruff](https://docs.astral.sh/ruff/) | Python linting |
| [uv](https://docs.astral.sh/uv/) | Locked, reproducible Python environments (`uv run --locked`) |
| [jsonschema](https://python-jsonschema.readthedocs.io/) | Validating change event envelopes against the contract schema |
| [Playwright](https://playwright.dev/) | Browser end-to-end tests (Chromium, desktop and mobile viewports) and the dashboard API-client unit test |
| [oxlint](https://oxc.rs/) and `tsc` | Dashboard linting and type-checking |
| pgvector/pgvector:pg16 | Real Postgres + pgvector for SQL integration tests |
| Docker Compose | Container builds, container-level unit runs, system smoke tests |
| [kind](https://kind.sigs.k8s.io/) | A disposable Kubernetes cluster for the release, scaling and API test |
| GitHub Actions | Running all of the above on pull requests and pushes to `main` |

## Unit tests

Counts are test functions; parametrized tests run more cases. All pass
offline.

### RAG service: `rag/tests/` (207 passed, 15 live skipped, in CI on 2026-12-15)

| File | Covers |
| --- | --- |
| `test_api.py` | Upload, list and inspect repositories; rejecting non-archives and path escapes; `/search` defaults, citations, 422 validation, 503 when the database or embedder is down; version, package and cosine filters |
| `test_retrieval.py` | Hybrid and vector search: filters and collections sent to SQL, keyword query building, vector dimension checks, result ordering, ranking settings, cross-encoder reranking (plus live checks on a read-only session) |
| `test_chunking.py` | Markdown chunking: code fences kept balanced, heading breadcrumbs, size bounds, lossless Unicode and minified lines |
| `test_document_formats.py` | Format detection and parsing for Markdown, JSON, OpenAPI, YAML, HTML, text and reStructuredText; unsafe YAML rejected; every format through freeze → restore → ingestion dry run |
| `test_dependencies.py` | Parsing `requirements*.txt`, `pyproject.toml` and `package.json`; name normalization; numeric version comparison; the `/repos/{id}/dependencies` endpoint, including degraded mode without a database |
| `test_cache_and_cli.py` | Reusing embeddings for unchanged chunks; source commit detection; search CLI arguments |
| `test_snapshots.py` | Frozen evaluation snapshots: byte preservation, hash mismatch detection, path and symlink escape rejection, labels matching real chunks |
| `test_evaluation.py`, `test_evaluation_workflow.py` | Retrieval metrics (Hit@k, MRR, evidence recall), frozen data checks, and failed runs keeping evidence without publishing metrics |
| `test_pipeline.py`, `test_manifest_cli.py`, `test_repo_watch.py` | Ingestion pipeline failure reporting, manifest scope, and the GitHub Action's upstream refresh with byte verification |
| `test_observability.py` | Structured request logs, request ID handling, `/version` never leaking secrets, failure logging without request bodies |
| `test_provision_database.py` | The serving database role is read-only |
| `test_subscriptions.py` | `GET /subscriptions`: an unmounted subscriber list is an empty state, an unreadable one is unavailable (503); each repository gets its latest report per change, newest first, from the per-repository and older shared files; malformed or non-GitHub report links are dropped; the Review now state (ready, reviewing, cooldown); supported packages and the install link |
| `test_repositories.py` | `GET /repositories/{owner}/{name}` and `.../reviews/{id}`: package statuses (affected, up to date, not affected, update available, reviewing), an open pull request outranking a newer review until it's merged, review history, one review's report and diff, 404 for unknown repositories and reviews |
| `test_security_reports.py` | Serving security monitor reports: read-only access, staleness, malformed reports shown as unavailable rather than clean |
| `test_database.py` | **Live only**: see [Integration tests](#integration-tests) |

### Agent: `agent/tests/` (203 passed, in CI on 2026-12-15)

| File | Covers |
| --- | --- |
| `test_repository.py` | The read-only repository tools: sensitive, binary and symlinked files skipped; path traversal rejected; UTF-8-safe truncation; bounded search results; `read_file` numbers its lines, matching `search_code`, so citations are exact |
| `test_retrieval_tool.py` | `search_documentation`: request body, filters, result trimming, and errors returned to the model rather than raised |
| `test_agent.py` | Tool registration with and without a workspace; model calls retry only transient statuses (429, 5xx) with exponential backoff; a still-unavailable model falls back to the next configured one, while other errors are raised without fallback |
| `test_config.py` | Defaults and environment overrides, including the model, location, retry and fallback settings |
| `test_events.py` | Change event envelopes: schema and model agreement, unknown fields ignored, readable validation errors, the task message, **prompt-injection containment**, the version-range regression, trigger rules and CLI exit codes |
| `test_hosted.py` | The review worker: the clone never puts the token in the command or `.git/config`; the agent works on the clone, which is deleted even when the run fails; trigger rules apply before cloning; edits that change code become a pull request, a not-affected review posts nothing, other results open (then update) an issue; outbox messages move to `done/`, `failed/` or stay for retry; review records written per repository; repository names are validated |
| `test_pull_request.py` | Proposed edits and pull requests: accepted edits recorded without touching the checkout, refused edits explained; one safe branch per package; a first review opens a PR, a later one force-updates the branch and edits the open PR; the earlier issue is closed in its favor |
| `test_onboarding.py` | Reviews of everything a repository is behind on: the task message, keyed reviews of an added package (own branch, marker and event id), malformed keys refused, the worker's onboarding path |
| `test_github_app.py` | GitHub App installation tokens: one per repository; a repository without the App is reported as not installed; minting and network failures are retryable; key and configuration problems are explained |
| `test_changelog.py`, `test_sdk_diff.py`, `test_package_registry.py` | The upstream tools: release-note sections in a version range ranked library changes first; SDK diffs between tags, including GitHub's truncated compare lists; PyPI/npm facts (yanked releases, required Python) |
| `test_evaluation.py` | The agent evaluation harness: every case loads and its reference fix passes its checks; scoring of correct fixes, partial fixes, unnecessary PRs and blocked cases; the model-only configuration has no upstream tools; case tests run offline with the case's own tests restored; the summary table |
| `test_inspection.py`, `test_live.py` | The volume-inspection smoke test's pass rule, and the earlier GitHub Actions flow in `live.py` (no longer deployed) |
| `test_server.py` | `/analyze` streaming order, failure reporting, input validation, **downgrading recommendations that cite unretrieved sources** to `insufficient_evidence`, and the local Qwen path |
| `test_retrieval_smoke.py` | Pass and fail rules of the live retrieval smoke test, without calling Gemini |

### Monitor: `monitor/tests/` (521 passed, in CI on 2026-12-15)

| File | Covers |
| --- | --- |
| `test_github.py` | The GitHub client against recorded fixtures: pagination, conditional requests (ETag/304), retries for server and network errors, rate limits |
| `test_check.py`, `test_backfill.py` | Detecting new commits and releases, first-run baselines, history gaps, one failing stream not stopping the others, saving progress after a crash, rebuilding history without duplicates |
| `test_manifest.py` | Turning events into versioned document manifests |
| `test_envelope.py` | Building change event envelopes; refusing backfilled events; schema validation of real examples; drift guards |
| `test_subscribe.py` | Subscribing from a repository's own dependency files: requirements, pyproject (PEP 621, dependency groups, Poetry) and package.json parsing with PyPI name normalization; vendored folders skipped; packages matched to integrations; `subscribers.json` entries added or updated without moving `since`; repositories with no monitored package refused |
| `test_notify.py` | Delivering changes to subscribed repositories, by dispatch or to the hosted worker's outbox: `subscribers.json` validation; only live events since subscribing; waiting for manifest so envelopes carry evidence; each delivery once (ledger); repositories already pinned at or past a release skipped; the dispatch request, with its payload validated against the contract schema; failures, rate limits and network errors left pending, never retried within a run; dry run |
| `test_webhook.py` | The GitHub App webhook: signature checks; install, uninstall, repositories added or removed, renames, transfers and archives; pushes that change dependency files, including the review of a newly added package that is behind; `/bridgewatch review` comments and Review now with the 30-minute cooldown |
| `test_github_app.py`, `test_onboarding_job.py`, `test_review_backfill.py` | App authentication and installation listing; starting a review as a Kubernetes Job built from the pipeline's template; filling in older review records |
| `test_registry.py`, `test_models.py`, `test_store.py`, `test_cli.py` | Source registry validation, models, the append-only data folder, and the command line |
| `test_security*.py` (5 files) | The vulnerability monitor: feed HTTP contracts with synthetic records, manifest fallbacks, emergency policy and report display |

### Pipelines and deploy: `pipelines/tests/`, `deploy/tests/` (15 passed, in CI on 2026-12-15)

- `pipelines/tests/test_workflow.py`: the Vertex pipeline's archive safety, artifact passing between stages without a shared filesystem, checksum failures stopping every stage, reproducible packaging, and no caching in the compiled pipeline.
- `pipelines/tests/test_train_polling.py`: the polling model's training script.
- `deploy/tests/test_manage.py`: Cloud Run deployments are authenticated and use secret references; `--dry-run` never runs commands; smoke tests reject stale deployments and never save tokens.

These run in the RAG environment, which has their dependencies (kfp), in the
rag copy of the CI Python job; their JUnit results are in the **reports-rag**
artifact as `junit-pipelines-deploy.xml`.

### Dashboard: `dashboard/tests/`

- `api-unit.spec.ts`: the API client keeps server error messages and handles a non-JSON proxy response.
- `api.unit.mjs` (run with `node --test`): the same API client's request and error handling.

## Integration tests

| Test | Components | Where it runs |
| --- | --- | --- |
| `rag/tests/test_database.py --live` | The real search SQL against Postgres + pgvector: historical snapshots, current-version selection, the cosine gate, exact package scope; schema matches Python | CI job **Retrieval SQL and snapshot versions**, using a pgvector service container initialized from `rag/sql/schema.sql` |
| Unit suites inside containers | Each Python service's tests run inside its built Docker image, and the dashboard API-client test inside the dashboard build image, so the shipped environment is tested, not only the developer's | CI job **Containers** |
| Compose smoke test | Dashboard → nginx proxy → RAG API: `/health` directly and through the proxy, a ZIP upload, and dependency extraction read back | CI job **Containers** |
| Envelope pipe | Monitor envelope output validated by the agent's models, through the shared example files | Unit suites on both sides |
| Monitor → GitHub dispatch (the earlier delivery; production uses the hosted worker) | The dispatch request `notify` sends (mocked GitHub) and the receiving workflow's summary step, run against a real envelope | `test_notify.py`; the receiving step runs on each real dispatch in the **BridgeWatch dependency evidence** workflow |

## System and end-to-end tests

| Test | User flow | Backend |
| --- | --- | --- |
| `dashboard/tests/pipeline.spec.ts` | Upload → extract dependencies → search → analyze, in **Auto** and **Iterative** modes, alongside security navigation; checks the exact API requests the browser sends; the empty state explains a search with no passages (unmonitored package or no match) | Mocked with Playwright routes |
| `dashboard/tests/subscriptions.spec.ts` | The Repositories page: connected repositories with links to their pull requests and issues, "None yet" for unreported ones, dates in UTC, the unconfigured empty state, an error that clears on Refresh, the install button and supported packages, Review now with its reviewing and cooldown states and refusals, and no Review now for repositories added without the App | Mocked |
| `dashboard/tests/repository.spec.ts` | A repository's page (packages, statuses, review history), a review's page with its report and diff, unknown repositories and reviews, reloading while a review runs, not-affected reviews without a GitHub link | Mocked |
| `dashboard/tests/security.spec.ts` | The security view: findings grouped by repository, loading and retry, unavailable data, unscanned repositories, malformed reports shown as errors without crashing | Mocked |
| `dashboard/tests/live-rag.spec.ts` | The real flow: upload `examples/ex-repo.zip`, extract, search, check that each passage links to a commit-pinned OpenAI release, then **Analyze** and verify the streamed structured recommendation | The real `compose.demo.yaml` stack (pgvector, BGE, reranker, Qwen) |
| Kubernetes release job | Build images → install on a kind cluster → build and gate the retrieval index → scale the dashboard 1 → 3 → 1 → upload a repository, search, run the agent and check an unsupported question returns no passages | kind, in CI |

The mocked browser tests run in a desktop (1440×1000) and a mobile viewport:
27 user-flow cases and the API-client test, each in both viewports (56 runs). The live
test runs on desktop only and is skipped unless `BRIDGEWATCH_DEMO_URL` is set.

## Coverage

- **What is measured:** each Python backend service's application package
  (`source = ["src"]` in its `pyproject.toml`), with branch coverage
  recorded. Scripts, notebooks and the dashboard (TypeScript, tested
  end-to-end with Playwright instead) are outside the line count.
- **Threshold:** at least **70% of lines in each service**, enforced twice:
  `fail_under = 70` in each `pyproject.toml`, and a CI step that runs
  [deploy/coverage_report.py](../deploy/coverage_report.py), fails the build
  below 70% and lists every function with uncovered lines.
- **Where results appear:** the run summary of each CI run, plus the
  **reports-rag**, **reports-agent** and **reports-monitor** artifacts
  (`coverage.xml`, `coverage.json`, `junit.xml`, `coverage-gaps.txt`).
  `coverage-gaps.txt` is the complete, line-by-line list; the tables below
  summarize it.

Line coverage from CI on `main` (commit `f82e9b3`, 2026-12-15):

| Service | What it is | Tests | Covered lines | Coverage |
| --- | --- | --- | --- | --- |
| Monitor | GitHub App webhook, release monitor, pipeline, security checks | 521 passed | 4,320 / 4,660 | 92.7% |
| RAG (backend API) | REST API for the dashboard, documentation search | 207 passed, 15 skipped | 1,149 / 1,239 | 92.7% |
| Agent | Review worker, agent tools, pull requests, evaluation harness | 203 passed | 1,973 / 2,283 | 86.4% |

The 15 skipped RAG tests need a PostgreSQL database with pgvector; CI runs
them in the separate "Real dashboard-to-RAG search" job against a disposable
database.

### What lacks tests, and why

Most uncovered lines fall into a few groups. They are listed by module and
function; line numbers are in `coverage-gaps.txt`.

**1. Command-line entry points and wiring.** Code that parses arguments,
reads the environment and calls a tested function. The functions they call
are tested; the glue is checked by the container smoke tests in CI.

| Service | Module | Functions |
| --- | --- | --- |
| Monitor | `cli.py` | `_run_manifest_command`, `_run_envelope_command`, `_run_subscribe_command`, `_run_backfill_reviews_command`, `_run_app_sync_command`, `_run_webhook_command`, and the `_print_*_report` helpers |
| Monitor | `security/cli.py` | `repositories`, `run_check`, `run_status`, `run_gate`, `_print_report` |
| Agent | `hosted.py` | `main`, `process_outbox` (error branch) |
| Agent | `handle_event.py` | `main`, `_run_once` |
| Agent | `evaluation.py` | `main`, `check_cases` (Docker test branch) |
| Agent | `server.py` | `main`, `health`, `_summarize` |
| RAG | `config.py` | module-level environment parsing |

**2. Live external services.** Code whose only job is to call Vertex AI
(Gemini, embeddings), Cloud SQL, the Kubernetes API, PyPI/npm or GitHub over
the network. Unit tests replace these with fakes at the boundary, so the
logic around them is tested but these few calls are not. They are exercised
by the deployed system and by the agent evaluation (`agent/evaluation/`),
which runs the real agent against 19 labeled cases.

| Service | Module | Functions |
| --- | --- | --- |
| RAG | `retrieval.py` | `connect`, `embed_query`, `_vertex_client` |
| RAG | `main.py` | `get_versions_connection`, `get_search_connection`, `get_embedder` |
| RAG | `registry.py` | `fetch_latest` |
| RAG | `local_models.py` | `encoder`, `cross_encoder` (local sentence-transformers models) |
| Agent | `hosted.py` | `analyze_repository`, `analyze_onboarding`, `clone_repository` (one branch each) |
| Agent | `onboarding.py` | `read_package_changelog` (the GitHub download inside the tool) |
| Agent | `tools/package_registry.py` | `get_json` |
| Agent | `github_app.py` | `GitHubAppTokens.__init__`, `close` |
| Monitor | `onboarding_job.py` | `launch_onboarding` (creating the Kubernetes Job) |
| Monitor | `registries.py` | `latest_version` |
| Monitor | `security/feeds.py` | `Feeds.request`, `sync_cves`, `bootstrap_cves`, `_import_snapshot` (OSV, GitHub advisories, CVE list downloads) |
| Monitor | `github.py` | `request_sbom`, `fetch_sbom`, `comment` |

**3. Manual smoke tests and an unused path.** Scripts run by hand against
real credentials, not part of the product's request path, and code kept for
reference.

| Service | Module | Functions |
| --- | --- | --- |
| Agent | `smoke_test.py`, `retrieval_smoke_test.py`, `inspection_smoke_test.py` | all (manual checks against Gemini and the deployed API) |
| Agent | `live.py` | `review`, `document_delta` (the earlier GitHub Actions flow, no longer deployed; its shared helpers moved to `edits.py`, which is tested) |
| RAG | `evaluation.py` | `load_dataset`, `source_commit`, parts of `evaluate` (the offline retrieval benchmark, run through DVC) |

**4. Error and edge branches.** One or two lines in otherwise tested
functions: a malformed file, an unexpected HTTP status, an empty result.
Examples: monitor `registry.py` (`_parse_*` validation errors),
`notify.py` (`_parse_subscriber`), `security/locks.py` and
`security/inventory.py` (unusual lock-file layouts), `review_backfill.py`;
agent `tools/repository.py` (path and size limits in `list_files`,
`read_file`, `search_code`), `edits.py`, `tools/changelog.py`
(`split_sections`); RAG `repositories.py`, `snapshots.py`,
`dependencies.py`, `subscriptions.py`.

The largest single gap is **monitor `security/check.py`** (`load_config`,
`vendor_observations`, `run_security_check`, `_save_scans`): the security
scan's orchestration against live advisory feeds. Its parsing and matching
functions are tested; the end-to-end scan is checked manually with
`bridgewatch-security check`.

## Continuous integration

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) runs on every pull
request, every push to `main`, and on demand. Results appear on the commit and pull
request, with reports attached to the run.

| Job | Runs | Artifacts |
| --- | --- | --- |
| **Python** (rag, agent, monitor in parallel) | `ruff` lint; pytest with coverage; the 70% gate; in the rag copy, also `pipelines/tests` and `deploy/tests` | `reports-<service>` |
| **Dashboard** | `oxlint`; type-check and production build; Playwright user flows (mocked) | `playwright-report` |
| **Containers** | Builds every image; unit suites inside the images; Compose system smoke test | Logs on failure |
| **Retrieval SQL and snapshot versions** | Live SQL tests against a pgvector service | n/a |
| **Real dashboard-to-RAG search** | `compose.demo.yaml` plus `live-rag.spec.ts` | Logs on failure |
| **Detect changes for the Kubernetes gate** | Decides whether the Kubernetes job is needed: only on pull requests that change its inputs (`deploy/k8s`, the services, demo data) | n/a |
| **Kubernetes** | kind release of `deploy/k8s`, retrieval gate, scaling and API checks; skipped on `main` | `kubernetes-evidence` |

Deployment is a separate workflow, [`deploy.yml`](../.github/workflows/deploy.yml)
(**CD**): when CI passes on `main`, it builds and pushes the four images tagged
with the commit, rolls them out to the GKE cluster with `kubectl apply -f k8s/`,
and checks the live site.

## Run the tests manually

Prerequisites: [uv](https://docs.astral.sh/uv/), Node 22, and Docker for the
integration and system tests. No cloud credentials are needed unless a step
says so.

**Python lint, unit tests and coverage**, the same commands CI uses:

```bash
for service in rag agent monitor; do
  (cd "$service" && uv sync --locked --group dev \
    && uv run ruff check . \
    && uv run pytest --cov --cov-report=term --cov-report=json:reports/coverage.json \
    && python ../deploy/coverage_report.py reports/coverage.json)
done
```

**Pipelines and deploy tests:**

```bash
uv run --project rag --all-groups --locked pytest -c rag/pyproject.toml -q pipelines/tests deploy/tests
```

**SQL integration tests** against a scratch pgvector database:

```bash
docker run -d --name bw-test-pg -e POSTGRES_PASSWORD=postgres -p 5432:5432 pgvector/pgvector:pg16
export PGHOST=localhost PGUSER=postgres PGDATABASE=postgres PGPASSWORD=postgres
psql -v ON_ERROR_STOP=1 -f rag/sql/schema.sql
(cd rag && uv run --locked pytest --live tests/test_database.py)
docker rm -f bw-test-pg
```

`--live` against the team's Cloud SQL instead needs the SQL proxy and
Application Default Credentials, and can make billable embedding requests
(see the [runbook](RUNBOOK.md#test-and-review-evidence)).

**Dashboard lint, build and browser tests** (mocked backend):

```bash
cd dashboard
npm ci
npm run lint
npm run build
npx playwright install chromium
npm run test:e2e
npx playwright show-report   # optional: the HTML report
```

**Live end-to-end test** on the local demo stack (the first start downloads
model weights):

```bash
docker compose -f compose.demo.yaml up -d --build --wait dashboard
(cd dashboard && BRIDGEWATCH_DEMO_URL=http://localhost:8080 npx playwright test tests/live-rag.spec.ts --project desktop)
docker compose -f compose.demo.yaml down
```

**Container smoke test**, as in CI:

```bash
docker compose -f compose.yaml up -d --build --wait rag dashboard
curl -f http://localhost:8000/health && curl -f http://localhost:8080/api/health
```

**Kubernetes (CI's kind gate):** follow [kubernetes.md](kubernetes.md); the CI job's steps in
`ci.yml` are the exact sequence.

## Known gaps

- **The live Gemini agent path is not tested in CI**, because it needs
  billed Vertex AI credentials. CI exercises the agent through the local Qwen
  model instead. A credentialed run is a manual check
  ([agent README](../agent/README.md), [examples](../examples/README.md)).
- **Agent answer quality is measured outside CI.** The labeled agent
  evaluation (19 cases, Docker-run tests, DVC stage `agent-eval`; see
  [agent/evaluation](../agent/evaluation/)) calls Gemini, so it runs on
  demand rather than on every push.
- **The agent has the lowest coverage (86%).** Uncovered lines are mainly
  manual smoke tests, CLI entry points and live Gemini/GitHub calls (see
  [Coverage](#coverage)).
