"""The one place that talks to the chat model."""

import os

import openai

openai.api_key = os.getenv("OPENAI_API_KEY")
DEFAULT_MODEL = "gpt-4o-mini"


def complete(messages, model=DEFAULT_MODEL, temperature=0.2):
    """Return the raw chat completion response."""
    return openai.ChatCompletion.create(model=model, messages=messages, temperature=temperature)
