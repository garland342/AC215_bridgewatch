"""Turn a Live decision response into checklist items for support agents."""

from openai import OpenAI

client = OpenAI()


def checklist(response_id: str) -> list[str]:
    response = client.live.responses.retrieve(response_id)
    items = []
    for question in response.questions:
        text = question.instructions.strip()
        if text.lower().startswith("optional"):
            continue
        items.append(text.rstrip(".") + "?")
    return items
