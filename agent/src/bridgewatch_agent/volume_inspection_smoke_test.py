"""Gemini-backed inspection demonstration for a repository volume mount."""

from __future__ import annotations

import asyncio
import os

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from bridgewatch_agent.agent import create_agent
from bridgewatch_agent.config import load_config
from bridgewatch_agent.inspection_smoke_test import validate_inspection_result


async def run_volume_inspection() -> tuple[set[str], set[str], str]:
    """Ask Gemini to inspect the explicitly mounted repository workspace."""

    workspace = os.environ.get("BRIDGEWATCH_WORKSPACE_ROOT", "").strip()
    if not workspace:
        raise RuntimeError("BRIDGEWATCH_WORKSPACE_ROOT must point to /data/repos/<repo-id>")
    if not workspace.startswith("/data/repos/"):
        raise RuntimeError("volume inspection requires a workspace under /data/repos/")

    agent = create_agent(load_config())
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name="bridgewatch", user_id="volume-demo")
    runner = Runner(agent=agent, app_name="bridgewatch", session_service=sessions)
    message = types.Content(
        role="user",
        parts=[
            types.Part(
                text=(
                    "Inspect the mounted repository and summarize its files and any "
                    "Stripe customer API usage. Search for Customer.create and inspect "
                    "any candidate source file before concluding whether the code uses "
                    "the API. Use the repository inspection tools as appropriate. Do "
                    "not modify anything."
                )
            )
        ],
    )

    tool_calls: set[str] = set()
    completed_tools: set[str] = set()
    final_text = ""
    async for event in runner.run_async(
        user_id="volume-demo",
        session_id=session.id,
        new_message=message,
    ):
        if event.content:
            for part in event.content.parts:
                if part.function_call:
                    tool_calls.add(part.function_call.name)
                if part.function_response:
                    completed_tools.add(part.function_response.name)
        if event.is_final_response() and event.content and event.content.parts:
            final_text = "".join(part.text or "" for part in event.content.parts)
    return tool_calls, completed_tools, final_text


def main() -> None:
    tool_calls, completed_tools, response = asyncio.run(run_volume_inspection())
    validate_inspection_result(
        tool_calls,
        completed_tools,
        response,
        expected_phrases=("client.py", "customer.create"),
    )
    print("Gemini shared-volume inspection passed.")
    print(f"Gemini selected tools: {sorted(tool_calls)}")
    print(response)


if __name__ == "__main__":
    main()
