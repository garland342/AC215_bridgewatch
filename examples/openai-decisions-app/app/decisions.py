"""Turn a Live decision response into checklist items for support agents."""

from openai import OpenAI

client = OpenAI()


def checklist(response_id: str) -> list[str]:
    response = client.live.responses.retrieve(response_id)
    items = []
    for question in response.questions:
        instructions = question.instructions
        if isinstance(instructions, str):
            text = instructions.strip()
        else:
            # Handle structured list (text, image, or JSON parts)
            parts = []
            for part in instructions:
                if isinstance(part, str):
                    parts.append(part)
                elif hasattr(part, "text") and part.text:
                    parts.append(part.text)
                elif isinstance(part, dict) and part.get("text"):
                    parts.append(part["text"])
            text = "".join(parts).strip()

        if text.lower().startswith("optional"):
            continue
        items.append(text.rstrip(".") + "?")
    return items
