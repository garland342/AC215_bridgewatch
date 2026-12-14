"""Thin wrapper over the model provider."""

from openai import OpenAI

_client = None


def _get_client():
    global _client
    if _client is None:
        _client = OpenAI()
    return _client


def one_word(prompt, model="gpt-3.5-turbo-instruct"):
    result = _get_client().completions.create(model=model, prompt=prompt, max_tokens=3, temperature=0)
    return result.choices[0].text.strip().lower()
