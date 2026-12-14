"""Plain text of SDK question instructions (a string, or structured parts since openai 3.37.0)."""


def instructions_text(instructions) -> str:
    if instructions is None:
        return ""
    if isinstance(instructions, str):
        return instructions
    parts = []
    for part in instructions:
        text = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
        if isinstance(text, str) and text:
            parts.append(text)
    return "\n".join(parts)
