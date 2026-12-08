from pathlib import Path

import pytest

from bridgewatch_agent.config import load_config


def test_load_config_uses_safe_defaults() -> None:
    config = load_config({})

    assert config.project == ""
    assert config.region == "us-central1"
    assert config.model == "gemini-3.5-flash"
    assert config.workspace_root is None
    assert config.rag_url == "http://localhost:8000"
    assert config.max_test_retries == 2
    assert config.execution_timeout_seconds == 120


def test_load_config_parses_overrides() -> None:
    config = load_config(
        {
            "GCP_PROJECT": "course-project",
            "GCP_REGION": "us-east1",
            "BRIDGEWATCH_AGENT_MODEL": "custom-model",
            "BRIDGEWATCH_WORKSPACE_ROOT": "~/repo",
            "BRIDGEWATCH_RAG_URL": "http://rag:8000/",
            "BRIDGEWATCH_MAX_TEST_RETRIES": "3",
            "BRIDGEWATCH_EXECUTION_TIMEOUT_SECONDS": "45",
        }
    )

    assert config.project == "course-project"
    assert config.region == "us-east1"
    assert config.model == "custom-model"
    assert config.workspace_root == Path("~/repo").expanduser()
    assert config.rag_url == "http://rag:8000"
    assert config.max_test_retries == 3
    assert config.execution_timeout_seconds == 45


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("GCP_REGION", ""),
        ("BRIDGEWATCH_AGENT_MODEL", ""),
        ("BRIDGEWATCH_MAX_TEST_RETRIES", "0"),
        ("BRIDGEWATCH_EXECUTION_TIMEOUT_SECONDS", "not-an-int"),
    ],
)
def test_load_config_rejects_invalid_values(name: str, value: str) -> None:
    with pytest.raises(ValueError):
        load_config({name: value})


def test_model_resilience_settings_have_defaults_and_overrides() -> None:
    defaults = load_config({})
    assert defaults.fallback_models == ()
    assert (defaults.model_retry_attempts, defaults.model_retry_initial_delay, defaults.model_retry_max_delay) == (5, 1.0, 60.0)

    config = load_config({
        "BRIDGEWATCH_AGENT_FALLBACK_MODELS": " gemini-3.5-pro , , gemini-3.5-flash",
        "BRIDGEWATCH_MODEL_RETRY_ATTEMPTS": "3",
        "BRIDGEWATCH_MODEL_RETRY_INITIAL_DELAY": "0.5",
        "BRIDGEWATCH_MODEL_RETRY_MAX_DELAY": "20",
    })
    assert config.fallback_models == ("gemini-3.5-pro",)  # blanks and the primary model are dropped
    assert (config.model_retry_attempts, config.model_retry_initial_delay, config.model_retry_max_delay) == (3, 0.5, 20.0)


@pytest.mark.parametrize("name, value", [
    ("BRIDGEWATCH_MODEL_RETRY_ATTEMPTS", "0"),
    ("BRIDGEWATCH_MODEL_RETRY_INITIAL_DELAY", "-1"),
    ("BRIDGEWATCH_MODEL_RETRY_MAX_DELAY", "soon"),
])
def test_invalid_model_resilience_settings_are_rejected(name: str, value: str) -> None:
    with pytest.raises(ValueError, match=name):
        load_config({name: value})
