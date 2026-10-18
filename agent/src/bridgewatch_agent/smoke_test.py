"""Live Vertex AI smoke test for the initial ADK agent."""

from __future__ import annotations

import asyncio

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from bridgewatch_agent.agent import root_agent
from bridgewatch_agent.config import load_config


async def run_smoke_test() -> str:
    """Send one prompt through ADK and return the final response text."""

    config = load_config()
    if not config.project:
        raise RuntimeError("Set GCP_PROJECT before running the live smoke test")

    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name="bridgewatch", user_id="smoke-test")
    runner = Runner(
        agent=root_agent,
        app_name="bridgewatch",
        session_service=sessions,
    )
    message = types.Content(
        role="user",
        parts=[types.Part(text="Reply with exactly: BridgeWatch smoke test passed.")],
    )

    final_text = ""
    async for event in runner.run_async(
        user_id="smoke-test",
        session_id=session.id,
        new_message=message,
    ):
        if event.is_final_response() and event.content and event.content.parts:
            final_text = "".join(part.text or "" for part in event.content.parts)
    return final_text


def main() -> None:
    print(asyncio.run(run_smoke_test()))


if __name__ == "__main__":
    main()
