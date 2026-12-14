"""Embeddings for the help-center search."""

from app.llm.client import client

EMBEDDING_MODEL = "text-embedding-3-small"


def embed(texts):
    resp = client().embeddings.create(model=EMBEDDING_MODEL, input=list(texts))
    return [item.embedding for item in resp.data]
