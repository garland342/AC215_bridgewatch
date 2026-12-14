"""Streamed replies for the chat widget."""

from app.llm.client import DEFAULT_MODEL, client


def stream_reply(messages, model=DEFAULT_MODEL):
    """Yield the reply's text as it arrives."""
    for chunk in client().chat.completions.create(model=model, messages=messages, stream=True):
        content = chunk.choices[0].delta.content if chunk.choices else None
        if content:
            yield content
