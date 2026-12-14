"""Embeddings for the help-center search."""

import openai

EMBEDDING_MODEL = "text-embedding-3-small"


def embed(texts):
    resp = openai.Embedding.create(model=EMBEDDING_MODEL, input=list(texts))
    return [item["embedding"] for item in resp["data"]]
