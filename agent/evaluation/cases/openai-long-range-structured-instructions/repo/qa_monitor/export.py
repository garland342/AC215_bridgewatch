"""Export a session's decision questions as CSV for the QA spreadsheet."""

from __future__ import annotations

import csv
import io


def questions_csv(session) -> str:
    """CSV with one line per question: trigger, name, type, instructions (one line)."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["trigger", "name", "type", "instructions"])
    for trigger in session.triggers or []:
        for q in trigger.decisions.questions:
            writer.writerow([trigger.event_type, q.name or "", q.type, q.instructions.replace("\n", " ").strip()])
    return out.getvalue()
