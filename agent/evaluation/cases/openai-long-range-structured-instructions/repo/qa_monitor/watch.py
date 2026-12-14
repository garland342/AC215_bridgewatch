"""Watch a live session and print rubric rows as triggers update."""

from __future__ import annotations

from openai import OpenAI

from qa_monitor.rubric import rubric_rows


def watch(session_id: str) -> None:
    client = OpenAI()
    session = client.live.sessions.retrieve(session_id)
    for row in rubric_rows(session):
        print(f"{row.fires_on:>20}  {row.kind:<10}  {row.label}")
