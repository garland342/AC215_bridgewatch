"""Streamed replies for the chat widget."""

import openai

from app.llm.client import DEFAULT_MODEL


def stream_reply(messages, model=DEFAULT_MODEL):
    """Yield the reply's text as it arrives."""
    for chunk in openai.ChatCompletion.create(model=model, messages=messages, stream=True):
        delta = chunk["choices"][0]["delta"]
        if "content" in delta:
            yield delta["content"]
