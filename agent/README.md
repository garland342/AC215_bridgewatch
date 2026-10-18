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
├── .env.example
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
