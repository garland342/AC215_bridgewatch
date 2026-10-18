"""Environment-backed configuration for the BridgeWatch agent."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AgentConfig:
    """Configuration needed to construct the initial agent."""

    project: str
    region: str
    model: str
    workspace_root: Path | None
    rag_url: str
    max_test_retries: int
    execution_timeout_seconds: int


def load_config(environ: dict[str, str] | None = None) -> AgentConfig:
    """Load and validate agent configuration from environment variables.

    ``environ`` is injectable to keep configuration tests independent of the
    developer's shell and credentials.
    """

    values = os.environ if environ is None else environ
    project = values.get("GCP_PROJECT", "").strip()
    region = values.get("GCP_REGION", "us-central1").strip()
    model = values.get("BRIDGEWATCH_AGENT_MODEL", "gemini-2.5-flash").strip()
    workspace = values.get("BRIDGEWATCH_WORKSPACE_ROOT", "").strip()
    rag_url = values.get("BRIDGEWATCH_RAG_URL", "http://localhost:8000").strip()

    if not region:
        raise ValueError("GCP_REGION must not be empty")
    if not model:
        raise ValueError("BRIDGEWATCH_AGENT_MODEL must not be empty")
    if not rag_url:
        raise ValueError("BRIDGEWATCH_RAG_URL must not be empty")

    return AgentConfig(
        project=project,
        region=region,
        model=model,
        workspace_root=Path(workspace).expanduser() if workspace else None,
        rag_url=rag_url.rstrip("/"),
        max_test_retries=_positive_int(values, "BRIDGEWATCH_MAX_TEST_RETRIES", 2),
        execution_timeout_seconds=_positive_int(
            values, "BRIDGEWATCH_EXECUTION_TIMEOUT_SECONDS", 120
        ),
    )


def _positive_int(values: dict[str, str], name: str, default: int) -> int:
    raw = values.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if value < 1:
        raise ValueError(f"{name} must be at least 1")
    return value
