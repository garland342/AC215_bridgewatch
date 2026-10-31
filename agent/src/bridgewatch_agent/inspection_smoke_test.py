"""Live ADK demonstration using a disposable repository."""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from bridgewatch_agent.agent import create_agent
from bridgewatch_agent.config import load_config


async def run_inspection_demo() -> tuple[set[str], set[str], str]:
    """Let Gemini choose repository inspection tools for a temporary project."""

    with tempfile.TemporaryDirectory(prefix="bridgewatch-inspection-") as directory:
        root = Path(directory)
        (root / "src").mkdir()
        (root / "src/client.py").write_text(
            "def create_customer(email):\n    return Customer.create(email=email)\n",
            encoding="utf-8",
        )
        (root / "README.md").write_text(
            "This sample integrates with the Stripe customer API.\n",
            encoding="utf-8",
        )
        config_values = dict(__import__("os").environ)
        config_values["BRIDGEWATCH_WORKSPACE_ROOT"] = str(root)
        config = load_config(config_values)
        agent = create_agent(config)

        sessions = InMemorySessionService()
        session = await sessions.create_session(app_name="bridgewatch", user_id="inspection-demo")
        runner = Runner(agent=agent, app_name="bridgewatch", session_service=sessions)
        message = types.Content(
            role="user",
            parts=[
                types.Part(
                    text=(
                        "Inspect this repository and summarize its files and where the "
                        "Stripe customer API is used. Use the repository inspection tools "
                        "as appropriate. Do not modify anything."
                    )
                )
            ],
        )

        tool_calls: set[str] = set()
        completed_tools: set[str] = set()
        final_text = ""
        async for event in runner.run_async(
            user_id="inspection-demo",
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


def validate_inspection_result(
    tool_calls: set[str],
    completed_tools: set[str],
    response: str,
    expected_phrases: tuple[str, ...] = ("src/client.py", "customer.create"),
) -> None:
    """Fail the demonstration unless tools ran and the answer has key evidence."""

    # search_documentation is always registered, and Gemini may reasonably
    # look up documentation for the API it finds; that is not a failure.
    known_tools = {"list_files", "read_file", "search_code", "search_documentation"}
    if not tool_calls:
        raise RuntimeError("Gemini did not invoke a repository inspection tool")
    if not tool_calls <= known_tools:
        raise RuntimeError(f"Gemini invoked unexpected tools: {sorted(tool_calls - known_tools)}")
    if not tool_calls <= completed_tools:
        raise RuntimeError(
            f"Tool calls without completed responses: {sorted(tool_calls - completed_tools)}"
        )
    answer = response.casefold()
    for phrase in expected_phrases:
        if phrase not in answer:
            raise RuntimeError(f"Gemini response omitted expected evidence: {phrase}")


def main() -> None:
    tool_calls, completed_tools, response = asyncio.run(run_inspection_demo())
    validate_inspection_result(tool_calls, completed_tools, response)
    print("Gemini inspection demonstration passed.")
    print(f"Gemini selected tools: {sorted(tool_calls)}")
    print(response)


if __name__ == "__main__":
    main()
