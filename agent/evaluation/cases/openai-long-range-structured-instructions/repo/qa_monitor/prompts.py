"""Reviewer-facing prompt text (plain strings written by our team, not SDK data)."""

REVIEW_INSTRUCTIONS = """
Listen to the call and score each rubric row.
Mark a row N/A when its trigger never fired.
"""


def reviewer_prompt(agent_name: str) -> str:
    instructions = REVIEW_INSTRUCTIONS.strip()
    first, *rest = instructions.splitlines()
    return f"{first} (agent: {agent_name})\n" + "\n".join(rest)
