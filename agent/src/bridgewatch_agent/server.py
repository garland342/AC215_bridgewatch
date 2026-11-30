"""``bridgewatch-agent-serve``: the agent over HTTP, for the dashboard.

Endpoints:

- ``GET /health``: liveness, plus the configured model.
- ``POST /analyze``: run the dependency upgrade analysis (``analysis.py``) on
  one uploaded repository. The repository is found by its ``repo_id`` under
  ``BRIDGEWATCH_REPOS_DIR`` (the ``repo-data`` volume, mounted read-only).

``/analyze`` streams newline-delimited JSON so the dashboard can show the
agent's progress while it works. Each line is one object with a ``type``:

- ``started``: the run began (``model``, ``dependencies``);
- ``tool_call``: the agent called a tool (``name``, ``args``);
- ``tool_result``: a tool returned (``name``, ``summary``);
- ``message``: intermediate text from the model (``text``);
- ``result``: the final ``report`` (Markdown) and ``recommendation`` (or null);
- ``error``: the run failed (``message``); nothing follows it.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from bridgewatch_agent.analysis import DependencyEvidence, build_analysis_message, parse_recommendation
from bridgewatch_agent.config import load_config

REPO_ID_PATTERN = re.compile(r"^[0-9a-f]{32}$")
MAX_DEPENDENCIES = 100
# Tool arguments are echoed to the dashboard; long ones are cut.
MAX_ARG_CHARS = 200

# Takes (task message, repository root) and yields progress events.
AgentStream = Callable[[str, Path], AsyncIterator[dict[str, Any]]]

app = FastAPI(title="Bridgewatch Agent")


class AnalyzeRequest(BaseModel):
    repo_id: str
    dependencies: list[DependencyEvidence] = Field(min_length=1, max_length=MAX_DEPENDENCIES)


def repos_dir() -> Path:
    return Path(os.getenv("BRIDGEWATCH_REPOS_DIR", "/data/repos"))


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok", "service": "agent", "model": load_config().model}


async def run_agent_stream(task: str, workspace: Path) -> AsyncIterator[dict[str, Any]]:
    """Run the agent on ``workspace`` and yield one event per tool call, result and message."""
    # Imported here so the tests never load ADK or Gemini.
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    from bridgewatch_agent.agent import create_agent

    agent = create_agent(replace(load_config(), workspace_root=workspace))
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name="bridgewatch", user_id="dashboard")
    runner = Runner(agent=agent, app_name="bridgewatch", session_service=sessions)
    message = types.Content(role="user", parts=[types.Part(text=task)])

    async for step in runner.run_async(user_id="dashboard", session_id=session.id, new_message=message):
        if not step.content or not step.content.parts:
            continue
        if step.is_final_response():
            yield {"type": "final", "text": "".join(part.text or "" for part in step.content.parts)}
            continue
        for part in step.content.parts:
            if part.function_call:
                yield {"type": "tool_call", "name": part.function_call.name, "args": _short_args(part.function_call.args)}
            elif part.function_response:
                response = part.function_response.response or {}
                citations = []
                if part.function_response.name == "search_documentation":
                    payload = response.get("result", response)
                    if isinstance(payload, dict):
                        citations = [r["source_uri"] for r in payload.get("results", [])
                                     if isinstance(r, dict) and r.get("source_uri") and r.get("content")]
                yield {
                    "source_uris": citations,
                    "type": "tool_result",
                    "name": part.function_response.name,
                    "summary": _summarize(part.function_response.response),
                }
            elif part.text and part.text.strip() and not part.thought:
                yield {"type": "message", "text": part.text.strip()}


def get_agent_stream() -> AgentStream:
    """The agent runner; replaced by a fake in tests."""
    return run_agent_stream


@app.post("/analyze")
def analyze(request: AnalyzeRequest, stream: AgentStream = Depends(get_agent_stream)) -> StreamingResponse:
    if not REPO_ID_PATTERN.match(request.repo_id):
        raise HTTPException(404, "Repository not found")
    workspace = repos_dir() / request.repo_id / "src"
    if not workspace.is_dir():
        raise HTTPException(404, "Repository not found")
    task = build_analysis_message(request.dependencies)

    async def events() -> AsyncIterator[str]:
        model = load_config().model
        yield _line({"type": "started", "model": model, "dependencies": len(request.dependencies)})
        try:
            final_text = ""
            followup_sources = set()
            if url := os.getenv("BRIDGEWATCH_OLLAMA_URL"):
                from bridgewatch_agent.local_analysis import local_stream
                analysis = local_stream(request.dependencies, workspace, url)
            else:
                analysis = stream(task, workspace)
            async for event in analysis:
                if event["type"] == "final":
                    final_text = event["text"]
                else:
                    if event["type"] == "tool_result" and event["name"] == "search_documentation":
                        followup_sources.update(event.get("source_uris", []))
                    yield _line(event)
        except Exception as error:  # Vertex AI, network, credentials: report and stop.
            yield _line({"type": "error", "message": f"agent run failed: {type(error).__name__}: {error}"})
            return
        report, recommendation = parse_recommendation(final_text)
        if recommendation:
            supplied = {dep.name: {doc.source_uri for doc in dep.documents if doc.content and doc.source_uri}
                        for dep in request.dependencies}
            changed = False
            for item in recommendation.dependencies:
                known = supplied.get(item.name, set()) | followup_sources
                if item.decision != "insufficient_evidence" and (not item.evidence or set(item.evidence) - known):
                    item.decision = "insufficient_evidence"
                    item.confidence = "low"
                    item.rationale = "The recommendation lacks citations to retrieved documentation."
                    item.target_version = None
                    item.breaking_changes, item.suggested_changes, item.affected_call_sites, item.evidence = [], [], [], []
                    changed = True
            if changed:
                recommendation.overall = "insufficient_evidence"
                report = recommendation.summary = "One or more dependencies need further documentation. See the individual decisions."
        yield _line({
            "type": "result",
            "report": report,
            "recommendation": recommendation.model_dump() if recommendation else None,
        })

    return StreamingResponse(events(), media_type="application/x-ndjson")


def _line(event: dict[str, Any]) -> str:
    return json.dumps(event) + "\n"


def _short_args(args: dict[str, Any] | None) -> dict[str, Any]:
    return {key: value if len(str(value)) <= MAX_ARG_CHARS else str(value)[:MAX_ARG_CHARS] + "…"
            for key, value in (args or {}).items()}


def _summarize(response: dict[str, Any] | None) -> str:
    """A few words on what a tool returned, for the activity log."""
    response = response or {}
    if "error" in response:
        return f"error: {response['error']}"
    for key in ("count", "match_count"):
        if key in response:
            return f"{response[key]} results"
    for key in ("results", "matches", "files"):
        if isinstance(response.get(key), list):
            return f"{len(response[key])} {key}"
    if "content" in response:
        return f"read {response.get('path', 'file')} ({len(str(response['content']))} characters)"
    return "ok"


def main() -> None:
    import uvicorn

    uvicorn.run(app, host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8001")))


if __name__ == "__main__":
    main()
