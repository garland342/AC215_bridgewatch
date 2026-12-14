"""Rank help-center articles by similarity to a question."""

from app.llm.embed import embed
from app.text import cosine


def rank(question, articles):
    vectors = embed([question, *articles])
    query, docs = vectors[0], vectors[1:]
    order = sorted(range(len(articles)), key=lambda i: cosine(query, docs[i]), reverse=True)
    return [articles[i] for i in order]
