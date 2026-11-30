"""Hybrid documentation search for the RAG API and the agent.

This module answers "which stored documentation passages are most relevant to
this question?" It reads the tables that ``scripts/ingest.py`` fills
(``documents`` and ``chunks`` in Cloud SQL) and never writes to them.

It is separate from ``scripts/search.py`` on purpose: that script is
vector-only, and ``scripts/verify.py`` checks its exact top-3 results, so it is
left unchanged. This module is what ``POST /search`` uses.

How a search works (hybrid search with Reciprocal Rank Fusion):

1. The question is embedded with the same Vertex AI model as the chunks, in
   ``RETRIEVAL_QUERY`` mode (ingestion uses ``RETRIEVAL_DOCUMENT``).
2. Two candidate lists are built from the chunks in scope:
   - vector: the chunks closest in meaning (pgvector cosine distance);
   - keyword: the chunks containing the question's words (Postgres full-text
     search over ``chunks.search_text``, ranked by ``ts_rank_cd``).
3. The lists are merged by Reciprocal Rank Fusion: each chunk scores
   ``1/(RRF_K + rank)`` for every list it appears in, and the totals decide the
   final order. RRF uses only positions, so the two lists' unrelated score
   scales (distance 0-2 vs. an unbounded keyword rank) never need combining.

Keyword search is what makes exact strings count: version numbers such as
``3.34.0`` appear in each changelog chunk's ``Section:`` line, and embeddings
are fuzzy about them. One known gap: Postgres keeps dotted names whole, so
``client.images.generate`` is a single token and the keyword list will not
match a query for ``images.generate``; the vector list still can. Whether that
matters is a question for the retrieval evaluation.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

import numpy as np
import psycopg
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from bridgewatch_rag import config, local_models

DEFAULT_LIMIT = 5
# Each chunk is up to ~700 tokens (examples up to ~1,400), so 20 results is
# already a lot of context for the agent's model.
MAX_LIMIT = 20
# Questions are embedded with auto_truncate=False, so overly long input would
# fail at Vertex AI; reject it here with a clear message instead.
MAX_QUERY_CHARS = 2000
# How many chunks each list contributes before fusion. Far more than MAX_LIMIT,
# so a chunk ranked moderately in both lists can still win overall.
CANDIDATES_PER_LIST = 50
# The standard RRF constant. Larger values flatten the difference between
# rank 1 and rank 10, so one list's top hit cannot dominate on its own.
RRF_K = 60
SOURCE_TYPES = ("external", "internal")
RETRIEVAL_MODES = ("vector", "hybrid")

# Takes the question text and returns its embedding vector.
Embedder = Callable[[str], Sequence[float]]


@dataclass(frozen=True)
class SearchResult:
    """One retrieved chunk, with what is needed to rank, read and cite it.

    Attributes:
        rank: 1-based position in the final, fused order.
        score: RRF score in hybrid mode; cosine similarity in vector mode.
        vector_rank, keyword_rank: The chunk's position in each candidate
            list, or ``None`` if it was not in that list. Shows *why* a chunk
            was returned, which is useful when evaluating retrieval.
        distance: Cosine distance to the question (0 = same direction).
        content: The stored chunk text, starting with its ``Section: ...``
            breadcrumb, which tells the reader where in the document it is.
        title, provider, source_type, source_uri: Identify the document.
            ``source_uri`` is commit-pinned for monitored documents.
        collection: The document collection it was found in, e.g.
            ``"upstream-monitor"`` (see ``config.SEARCH_COLLECTIONS``).
        document_key, commit_sha, committed_at, sdk_version, api_version:
            Version and provenance from the monitor's manifest. ``None`` for
            hand-curated documents, which do not record them.
    """

    rank: int
    score: float
    vector_rank: int | None
    keyword_rank: int | None
    distance: float | None
    content: str
    title: str | None
    provider: str | None
    source_type: str
    collection: str
    source_uri: str
    document_key: str | None
    commit_sha: str | None
    committed_at: str | None
    sdk_version: str | None
    api_version: str | None
    document_id: str | None = None
    chunk_position: int | None = None
    rerank_score: float | None = None


# One statement so the database does all filtering, ranking and fusion.
# Every filter appears once, in `scoped`, so both lists search exactly the same
# chunks. A NULL provider/source_type parameter means "no filter".
SCOPED_SQL = """
WITH scoped AS (
    SELECT c.document_id, c.position, c.embedding, c.search_text
    FROM chunks c
    JOIN documents d ON d.id = c.document_id
    WHERE d.tenant_id = %(tenant)s
      AND d.repo_id = ANY(%(collections)s)  -- repo_id holds the collection name
      AND (d.is_current OR %(sdk_version)s::text IS NOT NULL OR %(commit_sha)s::text IS NOT NULL
           OR %(api_version)s::text IS NOT NULL)
      AND (%(sdk_version)s::text IS NULL OR d.metadata->>'sdk_version' = %(sdk_version)s)
      AND (%(api_version)s::text IS NULL OR d.metadata->>'api_version' = %(api_version)s)
      AND (%(commit_sha)s::text IS NULL OR d.metadata->>'commit_sha' = %(commit_sha)s)
      AND (%(package)s::jsonb IS NULL OR d.metadata->'packages' @> %(package)s)
      AND c.embedding_model = %(model)s
      AND (%(source_type)s::text IS NULL OR d.source_type = %(source_type)s)
      AND (%(provider)s::text IS NULL OR d.metadata->>'provider' = %(provider)s)
)
"""
SEARCH_SQL = SCOPED_SQL + """,
vector_hits AS (
    SELECT document_id, position, distance,
           ROW_NUMBER() OVER (ORDER BY distance, document_id, position) AS rank
    FROM (
        SELECT document_id, position, embedding <=> %(vector)s AS distance
        FROM scoped
        ORDER BY distance, document_id, position
        LIMIT %(candidates)s
    ) nearest
),
keyword_hits AS (
    SELECT document_id, position,
           ROW_NUMBER() OVER (ORDER BY keyword_score DESC, document_id, position) AS rank
    FROM (
        SELECT s.document_id, s.position, ts_rank_cd(s.search_text, q.query) AS keyword_score
        FROM scoped s, websearch_to_tsquery('english', %(keywords)s) AS q(query)
        WHERE s.search_text @@ q.query
        ORDER BY keyword_score DESC, s.document_id, s.position
        LIMIT %(candidates)s
    ) matching
),
fused AS (
    SELECT document_id, position,
           v.rank AS vector_rank, k.rank AS keyword_rank, v.distance,
           COALESCE(1.0 / (%(rrf_k)s + v.rank), 0)
             + COALESCE(1.0 / (%(rrf_k)s + k.rank), 0) AS score
    FROM vector_hits v
    FULL OUTER JOIN keyword_hits k USING (document_id, position)
)
SELECT f.score, f.vector_rank, f.keyword_rank, COALESCE(f.distance, c.embedding <=> %(vector)s) AS distance, c.content,
       d.repo_id, d.source_type, d.source_uri, d.metadata,
       c.document_id, c.position AS chunk_position
FROM fused f
JOIN chunks c ON c.document_id = f.document_id AND c.position = f.position
JOIN documents d ON d.id = f.document_id
WHERE (%(min_similarity)s::float8 IS NULL OR 1 - (c.embedding <=> %(vector)s) >= %(min_similarity)s
       OR strpos(lower(c.content), lower(%(exact_phrase)s::text)) > 0)
ORDER BY f.score DESC, f.vector_rank NULLS LAST, f.document_id, f.position
LIMIT %(limit)s
"""

# The baseline uses exactly the same filtered corpus and query embedding as
# hybrid retrieval, but never executes keyword ranking or rank fusion.
VECTOR_SEARCH_SQL = SCOPED_SQL + """
SELECT 1.0 - (s.embedding <=> %(vector)s) AS score,
       ROW_NUMBER() OVER (ORDER BY s.embedding <=> %(vector)s, s.document_id, s.position) AS vector_rank,
       NULL::bigint AS keyword_rank, s.embedding <=> %(vector)s AS distance,
       c.content, d.repo_id, d.source_type, d.source_uri, d.metadata,
       c.document_id, c.position AS chunk_position
FROM scoped s
JOIN chunks c ON c.document_id = s.document_id AND c.position = s.position
JOIN documents d ON d.id = s.document_id
WHERE (%(min_similarity)s::float8 IS NULL OR 1 - (s.embedding <=> %(vector)s) >= %(min_similarity)s)
ORDER BY distance, s.document_id, s.position
LIMIT %(limit)s
"""


def search(
    query: str,
    *,
    connection: psycopg.Connection,
    embed: Embedder,
    provider: str | None = None,
    source_type: str | None = "external",
    limit: int = DEFAULT_LIMIT,
    collections: Sequence[str] | None = None,
    sdk_version: str | None = None,
    api_version: str | None = None,
    commit_sha: str | None = None,
    package_name: str | None = None,
    ecosystem: str | None = None,
    min_similarity: float | None = None,
    allow_scoped_phrase: bool = False,
    mode: str | None = None,
    candidates: int | None = None,
    rrf_k: int | None = None,
) -> list[SearchResult]:
    """Return the chunks most relevant to ``query``, best first.

    Args:
        query: The question or search terms, in words.
        connection: An open database connection (see ``connect``). Passed in
            so callers control connection lifetime and tests can substitute a
            fake.
        embed: Turns the question into a vector (see ``embed_query``). Passed
            in so tests never call Vertex AI.
        provider: Keep only documents whose metadata ``provider`` matches,
            e.g. ``"openai"``. ``None`` searches all providers.
        source_type: ``"external"`` (default: upstream documentation),
            ``"internal"`` (BridgeWatch's own docs) or ``None`` for both.
        limit: Number of results, from 1 to ``MAX_LIMIT``.
        collections: Document collections (values of documents.repo_id) to
            search; defaults to
            ``config.SEARCH_COLLECTIONS``.
        mode: ``vector`` or ``hybrid``; defaults to ``RETRIEVAL_MODE``.
        candidates: Candidate count per hybrid list (at least ``limit``),
            defaulting to ``RETRIEVAL_CANDIDATES``.
        rrf_k: Positive rank-fusion smoothing constant for hybrid mode,
            defaulting to ``RETRIEVAL_RRF_K``.

    Raises:
        ValueError: For an empty or overly long query, an out-of-range limit,
            an unknown source type or an empty collection list. Checked before any
            network call.
    """
    mode = config.RETRIEVAL_MODE if mode is None else mode
    candidates = config.RETRIEVAL_CANDIDATES if candidates is None else candidates
    rrf_k = config.RETRIEVAL_RRF_K if rrf_k is None else rrf_k
    if mode not in RETRIEVAL_MODES:
        raise ValueError(f"mode must be one of {RETRIEVAL_MODES}")
    if isinstance(candidates, bool) or not isinstance(candidates, int) or not limit <= candidates <= 10000:
        raise ValueError("candidates must be an integer between limit and 10000")
    if isinstance(rrf_k, bool) or not isinstance(rrf_k, int) or not 1 <= rrf_k <= 10000:
        raise ValueError("rrf_k must be an integer between 1 and 10000")
    query = query.strip()
    if not query:
        raise ValueError("query must not be empty")
    if len(query) > MAX_QUERY_CHARS:
        raise ValueError(f"query must be at most {MAX_QUERY_CHARS} characters")
    if not 1 <= limit <= MAX_LIMIT:
        raise ValueError(f"limit must be between 1 and {MAX_LIMIT}")
    if source_type is not None and source_type not in SOURCE_TYPES:
        raise ValueError(f"source_type must be one of {SOURCE_TYPES} or None")
    searched = list(config.SEARCH_COLLECTIONS if collections is None else collections)
    if not searched:
        raise ValueError("at least one document collection is required")

    if package_name is not None and not package_name.strip():
        raise ValueError("package_name must be nonempty")
    if (package_name is None) != (ecosystem is None) or ecosystem not in {None, "pypi", "npm"}:
        raise ValueError("package_name and ecosystem (pypi or npm) must be supplied together")
    if min_similarity is not None and not -1 <= min_similarity <= 1:
        raise ValueError("min_similarity must be between -1 and 1")
    params = {
        "package": Jsonb([{"name": package_name, "ecosystem": ecosystem}]) if package_name else None,
        "sdk_version": sdk_version, "api_version": api_version, "commit_sha": commit_sha,
        # A quoted change description can appear verbatim in a long changelog
        # whose whole-chunk embedding has low similarity. Scope and a minimum
        # phrase length prevent short, generic tokens bypassing the default gate.
        "exact_phrase": query if allow_scoped_phrase and package_name and len(query.split()) >= 4 else None,
        "min_similarity": min_similarity,
        "tenant": config.TENANT_ID,
        "collections": searched,
        "model": config.EMBEDDING_MODEL,
        "source_type": source_type,
        "provider": provider,
        "vector": checked_vector(embed(query)),
        "keywords": keyword_query(query),
        "candidates": candidates,
        "rrf_k": rrf_k,
        "limit": limit,
    }
    # dict_row regardless of how the caller's connection was configured.
    with connection.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(VECTOR_SEARCH_SQL if mode == "vector" else SEARCH_SQL, params).fetchall()
    return [to_result(rank, row) for rank, row in enumerate(rows, start=1)]


def keyword_query(query: str) -> str:
    """Turn a question into an OR search for ``websearch_to_tsquery``.

    Postgres's query parsers require *every* word to match (AND), so
    "openai 3.34.0 image changes" would only find chunks containing all four
    words. Joining the words with "or" lets a chunk match on any of them;
    ``ts_rank_cd`` still ranks chunks containing more of them higher.

    ``websearch_to_tsquery`` never raises on odd input, but gives meaning to
    double quotes (phrases) and a leading "-" (exclude), so both are removed.
    Stemming and stop words ("the", "in") are left to Postgres.
    """
    words = (word.lstrip("-") for word in query.replace('"', " ").split())
    return " or ".join(word for word in words if word)


def to_result(rank: int, row: dict[str, Any]) -> SearchResult:
    """Build a ``SearchResult`` from one row of ``SEARCH_SQL``.

    Provenance fields come from the document's metadata JSON, which differs
    by source: monitored documents carry commit and version fields,
    hand-curated ones do not, so missing keys become ``None``.
    """
    metadata = row["metadata"] or {}
    return SearchResult(
        rank=rank,
        score=float(row["score"]),
        vector_rank=row["vector_rank"],
        keyword_rank=row["keyword_rank"],
        distance=None if row["distance"] is None else float(row["distance"]),
        content=row["content"],
        title=metadata.get("title"),
        provider=metadata.get("provider"),
        source_type=row["source_type"],
        # Stored in the documents.repo_id column; named for what it means.
        collection=row["repo_id"],
        source_uri=row["source_uri"],
        document_key=metadata.get("document_key"),
        commit_sha=metadata.get("commit_sha"),
        committed_at=metadata.get("committed_at"),
        sdk_version=metadata.get("sdk_version"),
        api_version=metadata.get("api_version"),
        document_id=row.get("document_id"),
        chunk_position=row.get("chunk_position"),
    )


def connect() -> psycopg.Connection:
    """Open a read-only database connection for searching.

    Psycopg reads PGHOST, PGPORT, PGDATABASE, PGUSER and PGPASSWORD from the
    environment, as the ingestion scripts do. The session is read-only, so a
    search can never modify documents or chunks, and statements are capped at
    30 seconds.
    """
    connection = psycopg.connect(
        "",
        autocommit=True,
        connect_timeout=10,
        options="-c statement_timeout=30000 -c default_transaction_read_only=on",
        application_name="bridgewatch-search",
    )
    # Lets numpy vectors be sent as pgvector values.
    register_vector(connection)
    return connection


def embed_query(text: str) -> np.ndarray:
    """Embed a question with Vertex AI so it can be compared with chunks.

    The model and dimensions must match ingestion exactly (``scripts/common.py``
    ``embed``), since vectors from different models are not comparable; both
    read EMBEDDING_MODEL. This is a small, deliberate duplicate of that
    function: the scripts' module requires DOCS_BUCKET at import, which the
    API does not need.
    """
    from google.genai import types

    if config.EMBEDDING_MODEL == local_models.EMBEDDER:
        return checked_vector(next(local_models.encoder().query_embed(text)))
    if not config.GCP_PROJECT:
        raise RuntimeError("GCP_PROJECT must be set to embed search queries")
    response = _vertex_client(config.GCP_PROJECT, config.GCP_REGION).models.embed_content(
        model=config.EMBEDDING_MODEL,
        contents=text,
        config=types.EmbedContentConfig(
            task_type="RETRIEVAL_QUERY",
            output_dimensionality=config.EMBEDDING_DIMENSIONS,
            auto_truncate=False,
        ),
    )
    return checked_vector(response.embeddings[0].values)


def checked_vector(values: Sequence[float]) -> np.ndarray:
    """Return ``values`` as a float32 vector, rejecting the wrong size.

    A wrong-sized vector would fail inside Postgres with a less clear error,
    or, worse, mean the model or settings differ from ingestion's.
    """
    vector = np.asarray(values, dtype=np.float32)
    if vector.shape != (config.EMBEDDING_DIMENSIONS,):
        raise ValueError(
            f"expected a {config.EMBEDDING_DIMENSIONS}-dimensional embedding, got shape {vector.shape}"
        )
    return vector


@lru_cache(maxsize=1)
def _vertex_client(project: str, region: str):
    """Create the Vertex AI client once per process and reuse it.

    Creating a client is slow (credentials, connection setup); reusing one
    made embeddings several times faster in the ingestion experiments.
    """
    from google import genai
    from google.genai import types

    return genai.Client(
        vertexai=True,
        project=project,
        location=region,
        http_options=types.HttpOptions(
            timeout=30000,
            retry_options=types.HttpRetryOptions(attempts=2),
        ),
    )
