from pathlib import Path

import pytest

from bridgewatch_agent.config import load_config


def test_load_config_uses_safe_defaults() -> None:
    config = load_config({})

    assert config.project == ""
    assert config.region == "us-central1"
    assert config.model == "gemini-2.5-flash"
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
