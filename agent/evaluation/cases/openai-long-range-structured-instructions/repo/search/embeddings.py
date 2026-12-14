"""Embed QA notes for search."""

from openai import OpenAI


def embed(texts: list[str]) -> list[list[float]]:
    client = OpenAI()
    response = client.embeddings.create(model="text-embedding-3-small", input=texts)
    return [item.embedding for item in response.data]
