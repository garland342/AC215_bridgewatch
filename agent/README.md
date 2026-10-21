# BridgeWatch AI Agent Harness

This directory will contain BridgeWatch's autonomous software-maintenance agent.
The agent receives upstream API or SDK change events, investigates their impact on
a designated Python repository, proposes focused changes, and validates those
changes in an isolated execution environment.

The agent is intentionally separate from the existing `monitor/`, `rag/`, and
`dashboard/` components. Integration points should be explicit and small so that
each component can evolve independently.

## Current architecture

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

The monitor already defines a stable `ChangeEvent` shape in
`monitor/src/bridgewatch_monitor/models.py`. The agent should consume its
serialized fields without modifying the monitor. Relevant fields include:

- upstream integration and source kind;
- repository and watched path;
- change reference, title, timestamp, and URL;
- deterministic event ID for reproducibility.

### RAG retrieval

The existing RAG corpus and pgvector implementation remain the source of truth
for documentation retrieval. The agent will use a retrieval adapter with a
version-aware interface such as:

```python
search_documentation(
    query: str,
    *,
    provider: str | None = None,
    api_version: str | None = None,
    sdk_version: str | None = None,
    source_type: str | None = None,
)
```

The current RAG service exposes health and repository-upload endpoints, but no
HTTP search endpoint. The adapter must not duplicate the vector database. The
transport will be finalized with the RAG owner; an HTTP endpoint is preferred.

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
│       ├── retrieval.py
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
5. Connect the RAG adapter after its service interface is agreed.
6. Add authoritative web-search fallback with untrusted-content handling.
7. Connect bounded isolated test execution and failure feedback.
8. Demonstrate one end-to-end API or SDK migration.

Each phase should be implemented and verified separately before the next phase
begins.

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

The agent service does not write to `repo-data`, expose a port, or start a
FastAPI server.
