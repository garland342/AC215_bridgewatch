"""Live end-to-end check: the agent answers from retrieved documentation.

Runs the real agent (Gemini through Vertex AI) against a running RAG service
and asks about a specific upstream SDK release. It passes only if Gemini chose
search_documentation, the search returned passages, and the final answer cites
one of the commit-pinned source URIs those passages carried. That exercises
the whole chain: agent -> tool -> POST /search -> hybrid SQL -> Cloud SQL.

Needs the RAG service reachable at BRIDGEWATCH_RAG_URL with the monitor's
documents ingested (collection "upstream-monitor"); see the root README.
"""

from __future__ import annotations

import asyncio
from typing import Any

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from bridgewatch_agent.agent import create_agent
from bridgewatch_agent.config import load_config

QUESTION = "What changed in the openai-python SDK version 3.34.0? Cite your sources."


async def run_retrieval_smoke_test() -> tuple[set[str], list[dict[str, Any]], str]:
    """Ask the question; return tool names called, search responses, final text."""

    agent = create_agent(load_config())
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name="bridgewatch", user_id="retrieval-smoke")
    runner = Runner(agent=agent, app_name="bridgewatch", session_service=sessions)
    message = types.Content(role="user", parts=[types.Part(text=QUESTION)])

    tool_calls: set[str] = set()
    search_responses: list[dict[str, Any]] = []
    final_text = ""
    async for event in runner.run_async(
        user_id="retrieval-smoke",
        session_id=session.id,
        new_message=message,
    ):
        if event.content:
            for part in event.content.parts:
                if part.function_call:
                    tool_calls.add(part.function_call.name)
                if part.function_response and part.function_response.name == "search_documentation":
                    search_responses.append(dict(part.function_response.response))
        if event.is_final_response() and event.content and event.content.parts:
            final_text = "".join(part.text or "" for part in event.content.parts)
    return tool_calls, search_responses, final_text


def validate_retrieval_result(
    tool_calls: set[str], search_responses: list[dict[str, Any]], response: str
) -> str:
    """Fail unless documentation was retrieved and the answer cites it.

    Returns the cited source URI. Only commit-pinned URIs count (those whose
    passage has a commit_sha), so the check proves the answer points at an
    exact upstream version, not just any page.
    """

    if "search_documentation" not in tool_calls:
        raise RuntimeError("Gemini did not invoke search_documentation")
    errors = [r["error"] for r in search_responses if "error" in r]
    pinned_uris = {
        passage["source_uri"]
        for r in search_responses
        for passage in r.get("results", [])
        if passage.get("commit_sha") and passage.get("source_uri")
    }
    if not pinned_uris:
        detail = f" (tool errors: {errors})" if errors else ""
        raise RuntimeError(f"search_documentation returned no commit-pinned passages{detail}")
    cited = sorted(uri for uri in pinned_uris if uri in response)
    if not cited:
        raise RuntimeError("Gemini's answer does not cite any retrieved source_uri")
    return cited[0]


def main() -> None:
    tool_calls, search_responses, response = asyncio.run(run_retrieval_smoke_test())
    cited = validate_retrieval_result(tool_calls, search_responses, response)
    print("Gemini documentation retrieval passed.")
    print(f"Gemini selected tools: {sorted(tool_calls)}; searches: {len(search_responses)}")
    print(f"Cited: {cited}")
    print(response)


if __name__ == "__main__":
    main()
