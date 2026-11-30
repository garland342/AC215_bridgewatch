"""CPU models for the credential-free demo and controlled retrieval experiments."""
from functools import lru_cache

EMBEDDER = "BAAI/bge-base-en-v1.5"
RERANKER = "Xenova/ms-marco-MiniLM-L-6-v2"


@lru_cache(maxsize=1)
def encoder():
    from fastembed import TextEmbedding
    return TextEmbedding(EMBEDDER, threads=4)


@lru_cache(maxsize=1)
def cross_encoder():
    from fastembed.rerank.cross_encoder import TextCrossEncoder
    return TextCrossEncoder(RERANKER, threads=4)


def rerank(query, hits, limit, model=None):
    if not hits:
        return []
    from dataclasses import replace
    passages = [f"{hit.title}\n{hit.content}" for hit in hits]
    scores = (model or cross_encoder()).rerank(query, passages, batch_size=4)
    ranked = sorted(zip(scores, hits, strict=True), key=lambda pair: -pair[0])[:limit]
    return [replace(hit, rank=i, rerank_score=float(score)) for i, (score, hit) in enumerate(ranked, 1)]
