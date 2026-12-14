"""Turn a Live session's decision questions into rubric rows for QA reviewers.

The session comes from the OpenAI SDK's Live API (``client.live.sessions``):
each trigger carries the decision questions the model answers during a call.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass


@dataclass(frozen=True)
class RubricRow:
    key: str
    kind: str
    label: str
    fires_on: str


def _key(text: str) -> str:
    """A stable short id for a question without a name."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _label(text: str) -> str:
    """The question's first line, as shown to reviewers."""
    lines = text.strip().splitlines()
    return lines[0] if lines else ""


def rubric_rows(session) -> list[RubricRow]:
    """One row per decision question of every trigger in the session."""
    rows: list[RubricRow] = []
    for trigger in session.triggers or []:
        for q in trigger.decisions.questions:
            rows.append(
                RubricRow(
                    key=q.name or _key(q.instructions),
                    kind=q.type,
                    label=_label(q.instructions),
                    fires_on=trigger.event_type,
                )
            )
    return rows
