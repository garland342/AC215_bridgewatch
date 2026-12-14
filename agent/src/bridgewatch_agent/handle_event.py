"""``bridgewatch-agent-handle-event``: investigate one upstream change.

Reads a change event envelope (contracts/change_event.v1.schema.json) from a
file or stdin, decides whether it should be handled, and runs the agent on the
repository in BRIDGEWATCH_WORKSPACE_ROOT with a task message built from it:

    bridgewatch-monitor envelope <event_id> | bridgewatch-agent-handle-event -

The agent's report goes to stdout; a one-line summary of the tools it used
goes to stderr. Exit codes:

- 0: handled, or deliberately skipped (e.g. a prerelease);
- 1: the agent run failed (e.g. Vertex AI unavailable);
- 2: bad input: invalid envelope, refused event, missing workspace.

Not done yet: remembering which event_ids were already handled. The
contract's stable event_id makes that possible once delivery is a queue.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import sys
from collections import Counter
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from bridgewatch_agent.events import ChangeEnvelope, EnvelopeError, build_task_message, load_envelope

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_INVALID = 2


def should_handle(envelope: ChangeEnvelope, *, allow_prerelease: bool = False) -> tuple[bool, str]:
    """Apply the trigger rules; return (handle it?, reason when not).

    Raises:
        EnvelopeError: For an event that must never start agent work
            (backfilled history). The monitor refuses to send those, but the
            agent does not rely on that.
    """
    event = envelope.event
    if event.origin != "check":
        raise EnvelopeError(f"event {event.event_id[:12]} has origin {event.origin!r}; only live changes are handled")
    if event.prerelease and not allow_prerelease:
        return False, f"skipped: {event.ref} is a prerelease (use --allow-prerelease to handle it)"
    return True, ""


async def run_agent(
    task: str, workspace: Path | None = None, extra_tools: Sequence[Callable[..., Any]] = (), *,
    retrieval: bool = True,
) -> tuple[str, Counter[str]]:
    """Run the agent on one task; return its final text and tool-call counts.

    Each model call already retries transient errors (see ``create_agent``).
    If the model is still unavailable after that, the whole run is repeated
    with each fallback model (``BRIDGEWATCH_AGENT_FALLBACK_MODELS``) in turn;
    any other error, or the last model's, is raised.

    Args:
        task: The first message, from ``build_task_message``.
        workspace: The repository the agent may inspect. Defaults to
            ``BRIDGEWATCH_WORKSPACE_ROOT``; the hosted worker passes a fresh
            clone instead.
        extra_tools: Tools added for this run only (see ``create_agent``).
        retrieval: Include documentation search (off only for the
            evaluation harness's "model only" baseline).
    """
    from bridgewatch_agent.agent import is_transient_model_error
    from bridgewatch_agent.config import load_config

    config = load_config()
    if workspace is not None:
        config = dataclasses.replace(config, workspace_root=workspace)
    models = [config.model, *config.fallback_models]
    for index, model in enumerate(models):
        try:
            return await _run_once(task, dataclasses.replace(config, model=model), extra_tools, retrieval)
        except Exception as error:
            if index == len(models) - 1 or not is_transient_model_error(error):
                raise
            print(f"warning: {model} is unavailable ({error}); running the analysis again with "
                  f"{models[index + 1]}", file=sys.stderr)
    raise AssertionError("unreachable")  # the loop always returns or raises


async def _run_once(
    task: str, config, extra_tools: Sequence[Callable[..., Any]] = (), retrieval: bool = True
) -> tuple[str, Counter[str]]:
    """One agent run with one model."""
    # Imported here so --print-prompt and the tests never load ADK or Gemini.
    from google.adk.runners import Runner
    from google.adk.sessions import InMemorySessionService
    from google.genai import types

    from bridgewatch_agent.agent import create_agent

    agent = create_agent(config, extra_tools, retrieval=retrieval)
    sessions = InMemorySessionService()
    session = await sessions.create_session(app_name="bridgewatch", user_id="handle-event")
    runner = Runner(agent=agent, app_name="bridgewatch", session_service=sessions)
    message = types.Content(role="user", parts=[types.Part(text=task)])

    tool_calls: Counter[str] = Counter()
    final_text = ""
    # Each item is one step of the conversation (an ADK Event: a model message,
    # a tool call or a tool result), not a ChangeEvent; hence "step".
    async for step in runner.run_async(user_id="handle-event", session_id=session.id, new_message=message):
        if step.content:
            for part in step.content.parts:
                if part.function_call:
                    tool_calls[part.function_call.name] += 1
        if step.is_final_response() and step.content and step.content.parts:
            final_text = "".join(part.text or "" for part in step.content.parts)
    return final_text, tool_calls


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bridgewatch-agent-handle-event",
        description="Investigate one upstream change described by a change event envelope.",
    )
    parser.add_argument("envelope", help="envelope JSON file, or - to read stdin")
    parser.add_argument("--allow-prerelease", action="store_true", help="also handle prerelease versions")
    parser.add_argument(
        "--print-prompt",
        action="store_true",
        help="print the task message the agent would receive and stop (no Gemini call)",
    )
    args = parser.parse_args(argv)

    try:
        text = sys.stdin.read() if args.envelope == "-" else _read_file(args.envelope)
        envelope = load_envelope(text)
        handle, reason = should_handle(envelope, allow_prerelease=args.allow_prerelease)
    except (EnvelopeError, OSError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_INVALID
    if not handle:
        print(reason, file=sys.stderr)
        return EXIT_OK

    task = build_task_message(envelope)
    if args.print_prompt:
        print(task)
        return EXIT_OK

    from bridgewatch_agent.config import load_config

    try:
        workspace = load_config().workspace_root
    except ValueError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_INVALID
    if workspace is None:
        print(
            "error: set BRIDGEWATCH_WORKSPACE_ROOT to the repository to investigate "
            "(without one there are no call sites to find)",
            file=sys.stderr,
        )
        return EXIT_INVALID

    try:
        report, tool_calls = asyncio.run(run_agent(task))
    except Exception as error:  # Vertex AI, network, credentials: report and fail.
        print(f"error: agent run failed: {type(error).__name__}: {error}", file=sys.stderr)
        return EXIT_FAILED
    summary = ", ".join(f"{name} x{count}" for name, count in sorted(tool_calls.items())) or "none"
    print(f"event {envelope.event.event_id[:12]} ({envelope.event.version_label}); tools used: {summary}", file=sys.stderr)
    print(report)
    return EXIT_OK


def _read_file(path: str) -> str:
    with open(path, encoding="utf-8") as handle:
        return handle.read()


if __name__ == "__main__":
    sys.exit(main())
