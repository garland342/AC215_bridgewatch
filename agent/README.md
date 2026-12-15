# BridgeWatch AI Agent Harness

The agent reviews a repository against an upstream SDK upgrade, decides whether
the repository's code is affected, and proposes the fix. In production it runs
inside the review worker (`bridgewatch-agent-analyze`), which turns its result
into a pull request, an issue or nothing. This README starts with how a review
works today. [Hosted analysis](#hosted-analysis), [Docker integration](#docker-integration)
and the model notes after it are also current; the [Original design](#original-design)
sections describe the first prototype and remain for reference.

## How a review works

**Input.** One upgrade or several: package, ecosystem, the version the
repository uses and the version to review (the latest release, or a specific
release event). The worker clones the repository's default branch into a
temporary workspace.

**Model.** Gemini on Vertex AI (`BRIDGEWATCH_AGENT_MODEL`, with
`BRIDGEWATCH_AGENT_FALLBACK_MODELS` tried in turn when a call is rate-limited).
One Google ADK agent with ordinary, separately tested Python tools.

**Tools.**

| Tool | What it gives the agent | Code |
| --- | --- | --- |
| `read_changelog` / `read_package_changelog` | Every release-note section in the version range, breaking changes first: library changes, then API field changes; generated "Add support for…" notes are only counted | [tools/changelog.py](src/bridgewatch_agent/tools/changelog.py), [onboarding.py](src/bridgewatch_agent/onboarding.py) |
| `compare_sdk_versions` / `compare_package_versions` | The SDK's source diff between the two tags (and says when GitHub truncated the list) | [tools/sdk_diff.py](src/bridgewatch_agent/tools/sdk_diff.py), [onboarding.py](src/bridgewatch_agent/onboarding.py) |
| `check_package_versions` | Registry facts from PyPI/npm: yanked releases, required Python | [tools/package_registry.py](src/bridgewatch_agent/tools/package_registry.py) |
| `search_documentation` | Hybrid search over the ingested changelogs, API specs and migration guides | [tools/retrieval.py](src/bridgewatch_agent/tools/retrieval.py) |
| `list_files`, `read_file`, `search_code` | The repository, read-only, inside the workspace | [tools/repository.py](src/bridgewatch_agent/tools/repository.py) |
| `propose_edit` | Records an edit (`path`, exact `before`, `after`); rejects it at once if `before` isn't found exactly once, so the agent can correct it | [edits.py](src/bridgewatch_agent/edits.py) |

Upstream targets come from the message, never from the model, and upstream text
is passed in delimited data blocks as a prompt-injection guard.

**Output.** A markdown report with a verdict (`affected`, `not_affected` or
`blocked`), the affected `path:line` sites with cited evidence, and the
proposed edits, including the version pin. The worker then:

| Result | What appears on GitHub |
| --- | --- |
| Edits that change code | A pull request on `bridgewatch/<package>` (or `bridgewatch/upgrades` for a full review) with the report as its body; an earlier issue for the same review is closed |
| `not_affected` | Nothing; the review is recorded on the dashboard |
| `blocked`, no verdict, or `affected` without a code edit (a version bump alone isn't worth a PR) | An issue, so a person looks |

Every review is also recorded in the repository's report file, which the
dashboard's repository and review pages read.

**Quality.** Measured on labeled cases with tests run in Docker; see
[evaluation/README.md](evaluation/README.md#results). In the 108-run baseline
(18 cases, 3 repeats), the agent with its tools made the correct decision in
100% of runs and a correct fix in 97% of affected runs, against 94% and 80% for
the same model without upstream tools.

## Original design

*(The first prototype's plan, kept for reference. Some of it was built differently or not at all: there is no web search or test execution tool, the report now ends with a `Verdict:` line, the GitHub App decides which repositories a change affects, and the worker opens pull requests itself.)*

The intended flow is:

```text
monitor ChangeEvent
        |
        v
agent orchestration (Google ADK + Gemini on Vertex AI)
        |
        +--> repository inspection and bounded patching
        +--> documentation retrieval through the RAG adapter
        +--> authoritative web search fallback
        +--> isolated test execution
        |
        v
structured migration report
```

The first prototype will use one ADK root agent. Tools will be ordinary,
independently testable Python functions rather than a collection of specialized
agents.

## Planned boundaries

### Monitor input

The monitor hands the agent one upstream change at a time as a **change event
envelope**, defined in [`../contracts/`](../contracts/README.md)
(`change_event.v1.schema.json`): the `ChangeEvent` exactly as the monitor
recorded it, plus the document versions it produced, pinned to upstream
commits, as evidence. `src/bridgewatch_agent/events.py` validates it with
Pydantic models that mirror the schema (unknown properties are ignored; any
`contract_version` other than `"1"` is rejected) and turns it into the agent's
first message. Third-party text from the change (release names, commit
messages, document titles) is placed in a delimited block the message calls
data, so it cannot pose as instructions.

```bash
bridgewatch-monitor envelope <event_id> | bridgewatch-agent-handle-event -
bridgewatch-agent-handle-event envelope.json --print-prompt   # show the task; no Gemini call
```

`bridgewatch-agent-handle-event` refuses backfilled events, skips prereleases
unless `--allow-prerelease`, and needs `BRIDGEWATCH_WORKSPACE_ROOT` (the
repository to investigate). It prints the agent's report to stdout and the
tools it used to stderr; exit 0 means handled or skipped, 1 a failed agent
run, 2 invalid input. The report is free text for now (see "Structured
result"). Which repositories an event affects is not decided yet: whoever
runs the command chooses the workspace.

### RAG retrieval

The RAG corpus and pgvector database remain the source of truth for
documentation. The agent's `search_documentation` tool
(`src/bridgewatch_agent/tools/retrieval.py`) sends `POST {BRIDGEWATCH_RAG_URL}/search`
to the RAG service; the agent holds no database credentials. It is always
registered, since it needs no repository workspace:

```python
search_documentation(query: str, provider: str = "", max_results: int = 5) -> dict
```

The tool always searches external documentation, returns at most 10 passages
(each capped at 6,000 characters) with citation fields (`title`, `provider`,
`source_uri`, `commit_sha`, `committed_at`, `sdk_version`, `api_version`), and
drops ranking diagnostics the model does not need. Failures come back as
`{"error": ...}` dicts. There is no version parameter: versions appear in chunk
text (e.g. `Section: Changelog > 3.34.0 > Features`), not per-chunk metadata,
so the query should name the version and the RAG service's keyword matching
finds it.

### Repository workspace

All repository tools will receive an explicitly designated workspace root.
Paths must be resolved beneath that root, reject traversal, and account for
symlinks. The agent must not access arbitrary host paths, credentials, or
unrelated repositories.

### Execution

Test and code execution belongs in the isolated execution infrastructure owned
by the containerization component. The agent will depend on a narrow execution
interface and will not run model-generated shell commands directly on the
developer host. Execution must be bounded by time, output, and retry limits.

### External actions

The prototype may prepare a patch or report, but pushing branches, creating pull
requests, or changing external repositories requires explicit approval.

## Planned package layout

```text
agent/
├── src/bridgewatch_agent/
│   ├── __init__.py
│   ├── agent.py
│   ├── config.py
│   ├── prompts.py
│   └── tools/
│       ├── __init__.py
│       ├── repository.py
│       ├── retrieval.py      (implemented: search_documentation)
│       ├── web.py
│       └── execution.py
├── tests/
├── pyproject.toml
└── README.md
```

This layout is provisional. It may be simplified if the first implementation
shows that fewer modules are clearer.

## Incremental roadmap

1. Document and agree on interfaces and safety boundaries.
2. Add package configuration and verify one Gemini/ADK model call in the actual
   course GCP project.
3. Implement and test read-only repository inspection tools.
4. Add narrowly scoped patching and diff reporting.
5. Connect the RAG adapter after its service interface is agreed. (Done:
   `search_documentation` → `POST /search`.)
6. Add authoritative web-search fallback with untrusted-content handling.
7. Connect bounded isolated test execution and failure feedback.
8. Demonstrate one end-to-end API or SDK migration.

Each phase should be implemented and verified separately before the next phase
begins.

## Hosted analysis

`bridgewatch-agent-analyze --outbox monitor/data/outbox` is BridgeWatch's
own analysis worker, for repositories subscribed with `"delivery": "hosted"`
in the monitor's subscriber list (`monitor/data/subscribers.json`): BridgeWatch runs the agent with its own model
and its real documentation index, so the repository needs no workflow or API
key. For each message the monitor's `notify` wrote to the outbox
(`{"repository": "owner/name", "envelope": {...}}`), it:

1. shallow-clones the repository's default branch into a temporary folder;
2. runs the same trigger rules, task message and agent as
   `bridgewatch-agent-handle-event`, with the clone as the workspace and
   `BRIDGEWATCH_RAG_URL` as the search service;
3. reports the result: a pull request with the agent's edits when the
   repository is affected, an issue when the agent can't decide, nothing when
   it isn't affected (see [How a review works](#how-a-review-works)). A review
   updates the pull request or issue it opened before for the same change
   (found by a hidden `<!-- bridgewatch-event: ... -->` marker);
4. deletes the clone, and moves the message to `outbox/done/`.

Malformed or refused messages (e.g. backfilled events) move to
`outbox/failed/`; failures that may pass (network, model, GitHub) leave the
message in place for the next run, and the command exits 1. A message for a
repository the BridgeWatch GitHub App isn't installed on stays queued as
"waiting" (not a failure) until the owner installs it. `--no-issue`
previews: it prints each report and leaves the messages queued.
`--repository owner/name` and `--limit N` handle a subset, e.g. one message
while testing. The monitor's pipeline runs this as stage 5,
after a successful ingestion, so the change's documents are already
searchable.

It works as the BridgeWatch GitHub App (`BRIDGEWATCH_APP_ID` plus
`BRIDGEWATCH_APP_PRIVATE_KEY_PATH`, an absolute path, or
`BRIDGEWATCH_APP_PRIVATE_KEY`). For each message it looks up the installation
covering the repository and mints a token for that repository alone, valid
for an hour, just before cloning; the same token opens the pull request or issue, so both
come from `bridgewatch-ac-215[bot]`. No personal token is used. The token
reaches git through `GIT_CONFIG_*` environment variables as an HTTP header,
never on the command line or in the clone's `.git/config`. The clone
is read, never executed, and deleted after each run; only the report and the
proposed edits are kept. Search and the model are whatever the
environment points at: locally, the search stack
(`docker compose -f compose.yaml -f compose.search.yaml up -d rag`, which
reads the `upstream-monitor` collection) and Gemini on Vertex AI through
Application Default Credentials.

### Try hosted analysis without Google Cloud

Everything except search and the model is real (the clone and the issue);
those two run locally: the credential-free demo stack's search API, and
Gemini through a Google AI Studio API key instead of Vertex AI. This is how
[issue #25](https://github.com/garland342/AC215_bridgewatch/issues/25) was
produced (before the GitHub App existed; it now opens issues as the App). From
the repository root, with the App variables and `GEMINI_API_KEY` in `.env`, and
the App installed on the repository:

```bash
# 1. Search: start the demo stack and add the real CHANGELOG your monitor
#    recorded for the change (here openai v3.60.0) to its collection.
docker compose -f compose.demo.yaml up -d --build dashboard
python3 -c "import json; m = json.load(open('monitor/data/manifests/2026-11-26T191307Z.json')); \
json.dump([e for e in m if e['provider'] == 'openai'], open('/tmp/bw-evidence.json', 'w'))"
docker compose -f compose.demo.yaml run --rm --no-deps -v /tmp/bw-evidence.json:/evidence/manifest.json:ro \
  seed python scripts/ingest.py --manifest /evidence/manifest.json --repo-id local-seed --raw-dir /data/raw

# 2. Queue the change for a repository subscribed with "delivery": "hosted"
#    (monitor/data/subscribers.json). Delete the event's line from
#    monitor/data/notified.txt first to deliver it again.
(cd monitor && uv run bridgewatch-monitor notify)

# 3. Analyze: preview with --no-issue, then run again without it to report.
cd agent
val() { sed -n "s/^$1=//p" ../.env | tail -1; }
BRIDGEWATCH_APP_ID="$(val BRIDGEWATCH_APP_ID)" \
  BRIDGEWATCH_APP_PRIVATE_KEY_PATH="$(val BRIDGEWATCH_APP_PRIVATE_KEY_PATH)" \
  GOOGLE_API_KEY="$(val GEMINI_API_KEY)" GOOGLE_GENAI_USE_VERTEXAI=False \
  BRIDGEWATCH_RAG_URL=http://localhost:8000 \
  uv run bridgewatch-agent-analyze --outbox ../monitor/data/outbox --no-issue --limit 1
```

Variables are passed explicitly rather than with `--env-file`, because the
`.env` template selects Vertex AI (`GOOGLE_GENAI_USE_VERTEXAI=True`). Indexing
the openai CHANGELOG takes two to three minutes on a laptop; an analysis takes
one to two minutes and about twenty tool calls.

## Configuration and model access

The agent will use Google ADK with Gemini hosted on Vertex AI. Model name, GCP
project, region, credentials, RAG URL, workspace root, and execution limits must
be configurable through environment variables. The selected model and quota must
be verified against the team's actual GCP project; this repository does not yet
contain those credentials or a confirmed model choice.

Set these in the repository root `.env`; the variable names are in the
`agent/` section of [`../.env.example`](../.env.example).

## Structured result

The eventual public result should distinguish at least:

- `succeeded`: changes were made and validation passed;
- `failed`: the agent attempted work but validation or processing failed;
- `blocked`: required information, access, or infrastructure was unavailable;
- `no_changes`: no repository change was justified.

Reports should include modified files, a concise explanation, documentation
evidence, test results, unresolved issues, and the proposed diff or patch.

## Non-goals for the initial prototype

- multi-agent orchestration;
- a replacement vector database or document-ingestion pipeline;
- production deployment infrastructure;
- unrestricted GitHub or cloud access;
- arbitrary host execution;
- changes to independent validation tests to manufacture a passing result.

## Docker integration

The agent has an on-demand Docker Compose service under the `agent` profile.
Normal `docker compose up` does not start it. The image follows the monitor
conventions: Python 3.12, `uv`, locked dependencies, `/opt/venv`, and a
non-root `app` user.

The container receives the named `repo-data` volume read-only at `/data/repos`.
Set `BRIDGEWATCH_WORKSPACE_ROOT` to one repository beneath that mount, such as
`/data/repos/<repo-id>`. The agent does not default to the BridgeWatch checkout.

### Build

From the repository root:

```bash
docker compose --profile agent build agent
```

### Runtime credentials

For local development, use existing Application Default Credentials. Do not copy
or commit the credential file. Set the host path explicitly before each Docker
demonstration:

```bash
export BRIDGEWATCH_ADC_FILE="$HOME/.config/gcloud/application_default_credentials.json"
test -r "$BRIDGEWATCH_ADC_FILE" || {
  echo "Missing readable ADC file: $BRIDGEWATCH_ADC_FILE" >&2
  exit 2
}
```

The credential is mounted read-only only for that container invocation. The
entrypoint checks the mounted path and reports a clear error if it is missing or
unreadable.

### Self-contained Gemini smoke test

This verifies that the container can authenticate to Vertex AI and run the
minimal ADK agent:

```bash
docker compose --profile agent run --rm --no-deps \
  -v "$BRIDGEWATCH_ADC_FILE:/run/adc/application_default_credentials.json:ro" \
  agent bridgewatch-agent-smoke
```

### Gemini inspection through the shared volume

First ensure a repository exists under `repo-data` (for example, upload one
through the existing RAG `/repos` flow and note its returned `repo_id`). Then:

```bash
export BRIDGEWATCH_WORKSPACE_ROOT="/data/repos/<repo-id>"

docker compose --profile agent run --rm --no-deps \
  -e BRIDGEWATCH_WORKSPACE_ROOT \
  -v "$BRIDGEWATCH_ADC_FILE:/run/adc/application_default_credentials.json:ro" \
  agent bridgewatch-agent-volume-inspection
```

This is an end-to-end demonstration: Gemini runs through ADK and Vertex AI,
selects the read-only repository tools, and inspects the repository through the
read-only `/data/repos` mount. The command validates that tool calls completed
and that the final response contains expected repository evidence.

The `agent` service does not write to `repo-data`, expose a port, or start a
FastAPI server. The separate `agent-api` service (same image and profile) does:
`bridgewatch-agent-serve` serves `GET /health` and `POST /analyze` on port 8001
for the dashboard's analysis step. `/analyze` takes a `repo_id` and the
dependencies with their retrieved passages, runs the agent with that
repository (under `BRIDGEWATCH_REPOS_DIR`, read-only) as its workspace, and
streams newline-delimited JSON events: tool calls as they happen, then the
report and a structured recommendation (`analysis.py`).

### Gemini answering from retrieved documentation

Start the RAG API with search enabled (root README, `compose.search.yaml`),
then:

```bash
docker compose --profile agent run --rm --no-deps \
  -e BRIDGEWATCH_AGENT_MODEL=gemini-3.5-flash -e GOOGLE_CLOUD_LOCATION=global \
  -v "$BRIDGEWATCH_ADC_FILE:/run/adc/application_default_credentials.json:ro" \
  agent bridgewatch-agent-retrieval-smoke
```

It asks what changed in openai-python 3.34.0 and passes only if Gemini called
`search_documentation`, received passages, and cited one of their
commit-pinned `source_uri`s. Compose may warn about an orphan `sql-proxy`
container because this command omits the overlay file; do not pass
`--remove-orphans`, which would stop the proxy.

The defaults are now `gemini-3.5-flash` with `GOOGLE_CLOUD_LOCATION=us`
(`config.py`, `.env.example` and `compose.yaml`). The previous default,
`gemini-2.5-flash`, is no longer offered: it returned 404 NOT_FOUND for the team
project in every location tested on 2026-11-02 (seven US regions, `us`, `eu`,
`global`). The explicit overrides in the commands here (`global`) also work, and
are only needed if your `.env` still names the old model or a single region.

#### Model location and 429 errors

`GOOGLE_CLOUD_LOCATION` (read by the `google-genai` client that ADK uses) picks
where Vertex AI serves the model:

| Location | `gemini-3.5-flash` (tested 2026-11-02) |
| --- | --- |
| Single regions: `us-east1`, `us-east4`, `us-east5`, `us-south1`, `us-central1`, `us-west1`, `us-west4` | 404, not offered |
| `us` (US multi-region: any US data center, processing stays in the US) | works |
| `eu` (EU multi-region) | works |
| `global` (any region with capacity, worldwide) | works |

Both `global` and the multi-regions are shared capacity. During agent runs on
`global`, 3 of 5 first attempts failed with `429 RESOURCE_EXHAUSTED` (every
retry a minute later succeeded), and `bridgewatch-agent-handle-event` then
exits 1. A later burst test (3 rounds of 10 concurrent one-line requests to
each of `us` and `global`) got no 429s on either, so it could not tell them
apart: limits may count tokens per minute, which large agent prompts reach and
tiny test requests do not, and busy periods come and go.

Adopted, and still suggested:

1. Model `gemini-3.5-flash` with location `us` (now the default): it works and
   keeps processing in the US; no reliability difference from `global` was
   measured.
2. Done: every model call retries 429, 500, 502, 503 and 504 responses with
   exponential backoff and jitter (5 attempts, waiting from 1 s, doubling, up
   to 60 s; `BRIDGEWATCH_MODEL_RETRY_ATTEMPTS`, `…_INITIAL_DELAY`,
   `…_MAX_DELAY`), so a busy signal becomes a short delay instead of a failed
   run. Other errors, such as 400 or 401, are not retried.
3. Done: if the model is still unavailable after its retries, the analysis is
   run again with each model in `BRIDGEWATCH_AGENT_FALLBACK_MODELS`
   (comma-separated, none by default), e.g. `gemini-pro-latest` with a Gemini
   API key, a different model and so most likely different capacity. A
   `-latest` alias moves to newer models over time, so results can change
   without a code change. The hosted worker then leaves a message queued for
   the next run only if every model is unavailable.
4. Reserved capacity (Vertex AI provisioned throughput) only if 429s persist;
   likely overkill here.

Note that `config.py` reads `GCP_REGION` into `AgentConfig.region`, but nothing
passes it to ADK; the location actually used is `GOOGLE_CLOUD_LOCATION`.
`GCP_REGION` (`us-east1`) is the RAG service's embedding and Cloud SQL region.
