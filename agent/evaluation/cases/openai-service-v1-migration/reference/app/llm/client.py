"""The one place that talks to the chat model."""

from openai import OpenAI

DEFAULT_MODEL = "gpt-4o-mini"
_client = None


def client():
    """The shared client (reads OPENAI_API_KEY and OPENAI_BASE_URL)."""
    global _client
    if _client is None:
        _client = OpenAI()
    return _client


def complete(messages, model=DEFAULT_MODEL, temperature=0.2):
    """Return the chat completion response."""
    return client().chat.completions.create(model=model, messages=messages, temperature=temperature)
