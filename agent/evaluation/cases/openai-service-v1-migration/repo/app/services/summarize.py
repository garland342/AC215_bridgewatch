"""Ticket summaries for agents."""

from app.llm.client import complete
from app.llm.retry import with_fallback
from app.text import clip

SYSTEM = "Summarize the support ticket in one sentence."


@with_fallback(fallback=("The assistant is busy; try again shortly.", 0))
def summarize_ticket(ticket_text, model="gpt-4o-mini"):
    """Return (summary, tokens used)."""
    resp = complete([{"role": "system", "content": SYSTEM},
                     {"role": "user", "content": clip(ticket_text)}], model=model)
    summary = resp["choices"][0]["message"]["content"].strip()
    return summary, resp["usage"]["total_tokens"]
