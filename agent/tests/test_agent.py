from pathlib import Path

from bridgewatch_agent.agent import create_agent
from bridgewatch_agent.config import load_config


def test_agent_registers_repository_tools_for_explicit_workspace(tmp_path: Path) -> None:
    config = load_config({"BRIDGEWATCH_WORKSPACE_ROOT": str(tmp_path)})

    agent = create_agent(config)

    assert {tool.__name__ for tool in agent.tools} == {
        "list_files",
        "read_file",
        "search_code",
        "search_documentation",
    }


def test_agent_has_only_documentation_search_without_workspace() -> None:
    # Documentation search needs no repository; repository tools still do.
    agent = create_agent(load_config({}))

    assert [tool.__name__ for tool in agent.tools] == ["search_documentation"]


# -- resilience to a busy model service ----------------------------------------------


def test_model_calls_retry_transient_errors_with_backoff() -> None:
    agent = create_agent(load_config({"BRIDGEWATCH_MODEL_RETRY_ATTEMPTS": "4"}))

    retry = agent.model.retry_options
    assert agent.model.model == "gemini-3.5-flash"
    assert retry.attempts == 4 and retry.initial_delay == 1.0 and retry.max_delay == 60.0
    assert retry.exp_base == 2 and retry.jitter
    assert sorted(retry.http_status_codes) == [429, 500, 502, 503, 504]  # never 400 or 401


def test_only_busy_or_unavailable_errors_are_transient() -> None:
    from google.genai import errors

    from bridgewatch_agent.agent import is_transient_model_error

    busy = errors.ServerError(503, {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}})
    limited = errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})
    bad = errors.ClientError(400, {"error": {"code": 400, "message": "bad request", "status": "INVALID_ARGUMENT"}})
    assert is_transient_model_error(busy) and is_transient_model_error(limited)
    assert not is_transient_model_error(bad) and not is_transient_model_error(ValueError("x"))


def _busy():
    from google.genai import errors

    return errors.ServerError(503, {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}})


def test_a_busy_model_falls_back_to_the_next_one(monkeypatch, capsys) -> None:
    import asyncio
    from collections import Counter

    from bridgewatch_agent import handle_event

    monkeypatch.setenv("BRIDGEWATCH_AGENT_FALLBACK_MODELS", "gemini-3.5-pro, gemini-3.5-flash")
    tried = []

    async def run_once(task, config, extra_tools=(), retrieval=True):
        tried.append(config.model)
        if config.model == "gemini-3.5-flash":
            raise _busy()
        return "report", Counter({"search_code": 1})

    monkeypatch.setattr(handle_event, "_run_once", run_once)
    assert asyncio.run(handle_event.run_agent("task")) == ("report", Counter({"search_code": 1}))
    assert tried == ["gemini-3.5-flash", "gemini-3.5-pro"]  # the primary is not repeated as a fallback
    assert "running the analysis again with gemini-3.5-pro" in capsys.readouterr().err


def test_other_errors_and_the_last_models_error_are_raised(monkeypatch) -> None:
    import asyncio

    import pytest

    from bridgewatch_agent import handle_event

    monkeypatch.setenv("BRIDGEWATCH_AGENT_FALLBACK_MODELS", "gemini-3.5-pro")
    tried = []

    async def broken(task, config, extra_tools=(), retrieval=True):
        tried.append(config.model)
        raise RuntimeError("tool crashed")

    monkeypatch.setattr(handle_event, "_run_once", broken)
    with pytest.raises(RuntimeError, match="tool crashed"):
        asyncio.run(handle_event.run_agent("task"))
    assert tried == ["gemini-3.5-flash"]  # not a capacity problem: no fallback

    tried.clear()

    async def always_busy(task, config, extra_tools=(), retrieval=True):
        tried.append(config.model)
        raise _busy()

    monkeypatch.setattr(handle_event, "_run_once", always_busy)
    with pytest.raises(Exception, match="high demand"):
        asyncio.run(handle_event.run_agent("task"))
    assert tried == ["gemini-3.5-flash", "gemini-3.5-pro"]
