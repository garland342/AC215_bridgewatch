"""Environment-backed configuration for the BridgeWatch agent."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class AgentConfig:
    """Configuration needed to construct the initial agent.

    The model settings make runs survive the model service being busy, which
    happens (429 rate limits, 503 "high demand"):

    - each model call is retried on a transient error, with exponential
      backoff and jitter: ``model_retry_attempts`` tries in all, waiting from
      ``model_retry_initial_delay`` seconds, doubling, up to
      ``model_retry_max_delay``;
    - if the model is still unavailable, the whole analysis is run again with
      each of ``fallback_models`` in turn (``BRIDGEWATCH_AGENT_FALLBACK_MODELS``,
      comma-separated; none by default).
    """

    project: str
    region: str
    model: str
    workspace_root: Path | None
    rag_url: str
    max_test_retries: int
    execution_timeout_seconds: int
    fallback_models: tuple[str, ...] = ()
    model_retry_attempts: int = 5
    model_retry_initial_delay: float = 1.0
    model_retry_max_delay: float = 60.0


def load_config(environ: dict[str, str] | None = None) -> AgentConfig:
    """Load and validate agent configuration from environment variables.

    ``environ`` is injectable to keep configuration tests independent of the
    developer's shell and credentials.
    """

    values = os.environ if environ is None else environ
    project = values.get("GCP_PROJECT", "").strip()
    region = values.get("GCP_REGION", "us-central1").strip()
    model = values.get("BRIDGEWATCH_AGENT_MODEL", "gemini-3.5-flash").strip()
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
        fallback_models=tuple(
            name.strip()
            for name in values.get("BRIDGEWATCH_AGENT_FALLBACK_MODELS", "").split(",")
            if name.strip() and name.strip() != model
        ),
        model_retry_attempts=_positive_int(values, "BRIDGEWATCH_MODEL_RETRY_ATTEMPTS", 5),
        model_retry_initial_delay=_positive_float(values, "BRIDGEWATCH_MODEL_RETRY_INITIAL_DELAY", 1.0),
        model_retry_max_delay=_positive_float(values, "BRIDGEWATCH_MODEL_RETRY_MAX_DELAY", 60.0),
    )


def _positive_float(values: dict[str, str], name: str, default: float) -> float:
    raw = values.get(name, str(default)).strip()
    try:
        value = float(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be a number") from error
    if value <= 0:
        raise ValueError(f"{name} must be greater than 0")
    return value


def _positive_int(values: dict[str, str], name: str, default: int) -> int:
    raw = values.get(name, str(default)).strip()
    try:
        value = int(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if value < 1:
        raise ValueError(f"{name} must be at least 1")
    return value
