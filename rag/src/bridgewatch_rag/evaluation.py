"""Reproducible evaluation of the same retrieval function used by the API.

Relevance labels name a frozen source URI and literal evidence anchors rather
than chunk numbers, which can change when the chunker changes. A relevant hit
must contain all anchors for at least one evidence item in one chunk.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import statistics
import subprocess
import time
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from psycopg.rows import dict_row

from bridgewatch_rag import config, retrieval, snapshots

ROOT = Path(__file__).resolve().parents[3]


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def normalized(text: str) -> str:
    return " ".join(text.casefold().split())


@dataclass(frozen=True)
class Dataset:
    directory: Path
    corpus: tuple[dict[str, Any], ...]
    queries: tuple[dict[str, Any], ...]
    corpus_sha256: str
    queries_sha256: str


def load_dataset(directory: Path, split: str = "test") -> Dataset:
    """Validate snapshots and every label before selecting a development/test split."""
    directory = Path(directory).resolve()
    if split not in {"dev", "test", "all"}:
        raise ValueError("split must be dev, test or all")
    manifest_path = directory / "corpus/manifest.json"
    entries = snapshots.load_manifest(manifest_path)
    source_texts: dict[str, str] = {}
    sources = {entry["source_uri"]: entry for entry in entries}
    corpus = []
    for entry in entries:
        uri = entry["source_uri"]
        text = snapshots.read_snapshot(entry, manifest_path)
        source_texts[uri] = normalized(text)
        corpus.append({**entry, "content_hash": hashlib.sha256(text.encode("utf-8")).hexdigest()})
    query_path = directory / "queries.jsonl"
    queries = []
    ids = set()
    for line_number, line in enumerate(query_path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        query = json.loads(line)
        if not isinstance(query, dict):
            raise ValueError(f"query line {line_number} must be an object")
        query_id = query.get("id")
        if not isinstance(query_id, str) or not query_id or query_id in ids:
            raise ValueError("query IDs must be nonempty and unique")
        ids.add(query_id)
        if query.get("split") not in {"dev", "test"}:
            raise ValueError(f"query {query_id}: split must be dev or test")
        text = query.get("query")
        if not isinstance(text, str) or not text.strip() or len(text) > retrieval.MAX_QUERY_CHARS:
            raise ValueError(f"query {query_id}: invalid query text")
        if query.get("source_type") not in {"external", "internal", None}:
            raise ValueError(f"query {query_id}: invalid source_type")
        if query.get("provider") is not None and not isinstance(query["provider"], str):
            raise ValueError(f"query {query_id}: provider must be a string or null")
        evidence = query.get("expected_evidence")
        if not isinstance(evidence, list):
            raise ValueError(f"query {query_id}: expected_evidence must be a list")
        evidence_keys = set()
        for label in evidence:
            if not isinstance(label, dict) or label.get("source_uri") not in source_texts:
                raise ValueError(f"query {query_id}: evidence source is outside frozen corpus")
            anchors = label.get("contains")
            if not isinstance(anchors, list) or not anchors or any(
                not isinstance(anchor, str) or not anchor.strip() for anchor in anchors
            ):
                raise ValueError(f"query {query_id}: evidence needs nonempty literal anchors")
            if any(normalized(anchor) not in source_texts[label["source_uri"]] for anchor in anchors):
                raise ValueError(f"query {query_id}: evidence anchor missing from frozen snapshot")
            source = sources[label["source_uri"]]
            if query.get("provider") is not None and query["provider"] != source["provider"]:
                raise ValueError(f"query {query_id}: evidence is excluded by provider filter")
            if query.get("source_type") is not None and query["source_type"] != source["source_type"]:
                raise ValueError(f"query {query_id}: evidence is excluded by source_type filter")
            key = (label["source_uri"], tuple(normalized(anchor) for anchor in anchors))
            if key in evidence_keys:
                raise ValueError(f"query {query_id}: duplicate evidence item")
            evidence_keys.add(key)
        if split == "all" or query["split"] == split:
            queries.append(query)
    if not queries:
        raise ValueError(f"no queries in split {split}")
    return Dataset(directory, tuple(corpus), tuple(queries), snapshots.corpus_fingerprint(manifest_path), sha256(query_path))


def score_query(query: dict[str, Any], results: Sequence[retrieval.SearchResult]) -> dict[str, Any]:
    """Score answerable queries; preserve unanswerables without inventing abstention."""
    evidence = query["expected_evidence"]
    matches = []
    for label in evidence:
        ranks = [position for position, result in enumerate(results, 1)
                 if result.source_uri == label["source_uri"] and all(
                     normalized(anchor) in normalized(result.content) for anchor in label["contains"]
                 )]
        matches.append(min(ranks) if ranks else None)
    relevant_ranks = [rank for rank in matches if rank is not None]
    answerable = bool(evidence)
    return {
        "answerable": answerable,
        "result_count": len(results),
        "evidence_first_ranks": matches,
        "hit_at_1": float(1 in relevant_ranks) if answerable else None,
        "hit_at_5": float(any(rank <= 5 for rank in relevant_ranks)) if answerable else None,
        "reciprocal_rank": (1.0 / min(relevant_ranks) if relevant_ranks else 0.0) if answerable else None,
        "complete_evidence_at_5": float(all(rank is not None and rank <= 5 for rank in matches)) if answerable else None,
        "evidence_recall_at_5": (
            sum(rank is not None and rank <= 5 for rank in matches) / len(evidence)
        ) if answerable else None,
    }


def aggregate(records: Sequence[dict[str, Any]]) -> dict[str, int | float]:
    answerable = [record for record in records if record["answerable"]]
    unanswerable = [record for record in records if not record["answerable"]]
    metrics: dict[str, int | float] = {
        "query_count": len(records), "answerable_count": len(answerable),
        "unanswerable_count": len(unanswerable),
        "unanswerable_results_returned": sum(record["result_count"] > 0 for record in unanswerable),
    }
    if answerable:
        for output, field in (("hit_at_1", "hit_at_1"), ("hit_at_5", "hit_at_5"),
                              ("mrr", "reciprocal_rank"), ("complete_evidence_at_5", "complete_evidence_at_5"), ("evidence_recall_at_5", "evidence_recall_at_5")):
            metrics[output] = statistics.mean(record[field] for record in answerable)
    if unanswerable:
        metrics["false_accept_rate"] = statistics.mean(record["result_count"] > 0 for record in unanswerable)
    if answerable:
        metrics["answerable_coverage"] = statistics.mean(record["result_count"] > 0 for record in answerable)
    if records:
        metrics["retrieval_seconds_mean"] = statistics.mean(record["retrieval_seconds"] for record in records)
    return metrics


def validate_settings(*, collections: Sequence[str], modes: Sequence[str], limit: int,
                      candidates: int, rrf_k: int) -> None:
    """Validate settings before any workflow stage or embedding request runs."""
    if not collections or any(not isinstance(item, str) or not item.strip() for item in collections):
        raise ValueError("at least one named evaluation collection is required")
    if not modes or len(set(modes)) != len(modes) or any(mode not in retrieval.RETRIEVAL_MODES for mode in modes):
        raise ValueError("modes must be unique vector/hybrid values")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 5 <= limit <= retrieval.MAX_LIMIT:
        raise ValueError("evaluation limit must be between 5 and 20 to measure hit@5")
    if not isinstance(candidates, int) or isinstance(candidates, bool) or not limit <= candidates <= 10000:
        raise ValueError("candidates must be an integer between limit and 10000")
    if not isinstance(rrf_k, int) or isinstance(rrf_k, bool) or not 1 <= rrf_k <= 10000:
        raise ValueError("rrf_k must be an integer between 1 and 10000")


def verify_database_corpus(connection, dataset: Dataset, collections: Sequence[str]) -> list[dict[str, Any]]:
    """Reject a changing or stale database corpus instead of mislabeling the result."""
    with connection.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """SELECT d.id, d.source_uri, d.repo_id, d.metadata->>'content_hash' AS content_hash,
                      count(c.position) AS chunks
               FROM documents d LEFT JOIN chunks c ON c.document_id = d.id AND c.embedding_model = %(model)s
               WHERE d.tenant_id = %(tenant)s AND d.repo_id = ANY(%(collections)s) AND d.is_current
               GROUP BY d.id, d.source_uri, d.repo_id, d.metadata->>'content_hash'
               ORDER BY d.source_uri, d.id""",
            {"model": config.EMBEDDING_MODEL, "tenant": config.TENANT_ID, "collections": list(collections)},
        ).fetchall()
    expected = {entry["source_uri"]: entry["content_hash"] for entry in dataset.corpus}
    actual = {row["source_uri"]: row["content_hash"] for row in rows}
    if len(rows) != len(expected) or actual != expected or any(not row["chunks"] for row in rows):
        raise ValueError("database collection does not match frozen corpus URI/hash/model; ingest snapshots into a dedicated collection")
    return [dict(row) for row in rows]


def code_fingerprint() -> str:
    digest = hashlib.sha256()
    paths = sorted((ROOT / "rag/src").rglob("*.py")) + sorted((ROOT / "rag/scripts").glob("*.py"))
    paths += [ROOT / "rag/pyproject.toml", ROOT / "rag/uv.lock"]
    for path in paths:
        if path.exists():
            digest.update(path.relative_to(ROOT).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


def export_document_vectors(connection, collections: Sequence[str], output: Path) -> str:
    """Preserve the exact indexed float32 vectors, since hosted models can change."""
    with connection.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(
            """SELECT c.document_id, c.position, c.input_hash, c.embedding_model, c.content, c.embedding,
                      d.source_uri, d.repo_id, d.source_type, d.metadata
               FROM chunks c JOIN documents d ON d.id = c.document_id
               WHERE d.tenant_id = %(tenant)s AND d.repo_id = ANY(%(collections)s)
                 AND d.is_current AND c.embedding_model = %(model)s
               ORDER BY c.document_id, c.position""",
            {"tenant": config.TENANT_ID, "collections": list(collections), "model": config.EMBEDDING_MODEL},
        ).fetchall()
    documents = []
    for row in rows:
        entry = dict(row)
        vector = entry["embedding"]
        # pgvector 0.5+ returns a Vector wrapper; older adapters return numpy.
        if hasattr(vector, "to_numpy"):
            vector = vector.to_numpy()
        entry["embedding"] = retrieval.checked_vector(vector).tolist()
        documents.append(entry)
    write_json(output, {"embedding_model": config.EMBEDDING_MODEL,
                        "dimensions": config.EMBEDDING_DIMENSIONS, "chunks": documents})
    return sha256(output)


def source_commit() -> str:
    if commit := os.getenv("SOURCE_COMMIT"):
        return commit
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True,
                                       stderr=subprocess.DEVNULL).strip()
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        raise RuntimeError("Set SOURCE_COMMIT when Git metadata is unavailable") from error


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")


def write_html(output: Path, report: dict[str, Any], metrics: dict[str, Any]) -> None:
    content = "<!doctype html><meta charset='utf-8'><title>Bridgewatch retrieval evaluation</title>"
    content += "<style>body{font:16px system-ui;max-width:1100px;margin:3rem auto}pre{white-space:pre-wrap}td,th{padding:.5rem;text-align:left}table{border-collapse:collapse}tr{border-bottom:1px solid #ddd}</style>"
    content += "<h1>Bridgewatch retrieval evaluation</h1>"
    content += f"<p>Run: {html.escape(report['run_id'])}. Success: {report['success']}.</p>"
    content += "<p>Hit@1/@5, MRR and evidence recall score answerable queries only. MRR is truncated at the configured retrieval limit. Evidence recall is the mean fraction of evidence items found in the first five chunks. Unanswerable queries are reported separately; this baseline uses no similarity cutoff. Retrieval timings exclude embedding time; paired modes reuse the identical query vector.</p>"
    content += "<h2>Metrics</h2><pre>" + html.escape(json.dumps(metrics, indent=2)) + "</pre>"
    content += "<h2>Per-query results</h2><table><tr><th>Query</th><th>Mode</th><th>Evidence first ranks</th><th>Retrieval seconds</th></tr>"
    for record in report["queries"]:
        content += "<tr>" + "".join(f"<td>{html.escape(str(record.get(key)))}</td>" for key in (
            "id", "mode", "evidence_first_ranks", "retrieval_seconds")) + "</tr>"
    content += "</table><h2>Run provenance</h2><pre>" + html.escape(json.dumps(
        {key: value for key, value in report.items() if key != "queries"}, indent=2)) + "</pre>"
    (output / "report.html").write_text(content, encoding="utf-8")


def evaluate(
    dataset_dir: Path, output_dir: Path, *, collections: Sequence[str],
    modes: Sequence[str] | None = None, split: str = "test", limit: int = 5,
    candidates: int = 50, rrf_k: int = 60, run_id: str | None = None,
    track: bool = True, connection_factory: Callable | None = None,
    embed: retrieval.Embedder | None = None,
) -> dict[str, Any]:
    """Run against production SQL and always write a success/failure report.

    Dependencies are injectable for offline tests; the CLI always uses the real
    database and Vertex AI. DVCLive is required unless explicitly disabled.
    """
    output = Path(output_dir).resolve()
    output.mkdir(parents=True, exist_ok=True)
    if (output / "run.json").exists():
        raise FileExistsError(f"evaluation output already contains a run: {output}")
    started = time.perf_counter()
    modes = tuple(modes or (config.RETRIEVAL_MODE,))
    report: dict[str, Any] = {
        "schema_version": 1, "run_id": run_id or output.name, "success": False,
        "started_at": datetime.now(UTC).isoformat(), "split": split, "queries": [],
        "modes": list(modes), "collections": list(collections), "tenant_id": config.TENANT_ID,
        "embedding_model": config.EMBEDDING_MODEL, "embedding_dimensions": config.EMBEDDING_DIMENSIONS,
        "embedding_region": config.GCP_REGION, "gcp_project": config.GCP_PROJECT,
        "ranking": {"limit": limit, "candidates": candidates, "rrf_k": rrf_k},
        "tracking_enabled": track, "embedding_calls": 0, "embedding_seconds": 0.0,
        "timing_policy": "embedding measured once per unique query; modes rotate execution order by query; retrieval excludes embedding",
        "execution_order": [],
    }
    metrics: dict[str, Any] = {}
    query_vectors: list[dict[str, Any]] = []
    try:
        validate_settings(collections=collections, modes=modes, limit=limit, candidates=candidates, rrf_k=rrf_k)
        dataset = load_dataset(Path(dataset_dir), split)
        report.update({"source_commit": source_commit(), "code_sha256": code_fingerprint(),
                       "corpus_sha256": dataset.corpus_sha256, "queries_sha256": dataset.queries_sha256,
                       "corpus_documents": len(dataset.corpus), "query_count": len(dataset.queries)})
        tracker = None
        if track:
            try:
                from dvclive import Live
            except ImportError as error:
                raise RuntimeError("DVCLive tracking is required; install the project's tracking dependency group") from error
            tracker = Live(dir=str(output / "dvclive"), save_dvc_exp=False, dvcyaml=None, report="html")
        context = tracker if tracker is not None else nullcontext()
        factory = connection_factory or retrieval.connect
        embed_query = embed or retrieval.embed_query
        with context as live, factory() as connection:
            # Pin both modes to one consistent read-only database snapshot.
            transaction = connection.transaction() if hasattr(connection, "transaction") else nullcontext()
            with transaction:
                if hasattr(connection, "transaction"):
                    connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                report["database_corpus"] = verify_database_corpus(connection, dataset, collections)
                report["document_vectors_file"] = "document-vectors.json"
                report["document_vectors_sha256"] = export_document_vectors(
                    connection, collections, output / report["document_vectors_file"])
                if live is not None:
                    live.log_params({key: report[key] for key in ("run_id", "source_commit", "code_sha256",
                                    "corpus_sha256", "queries_sha256", "embedding_model", "split", "ranking", "modes")})
                vectors: dict[str, Any] = {}
                for query_index, query in enumerate(dataset.queries):
                    text = query["query"].strip()
                    embedding_seconds = 0.0
                    if text not in vectors:
                        embedding_started = time.perf_counter()
                        vectors[text] = retrieval.checked_vector(embed_query(text))
                        embedding_seconds = time.perf_counter() - embedding_started
                        report["embedding_calls"] += 1
                        report["embedding_seconds"] += embedding_seconds
                    vector_hash = hashlib.sha256(vectors[text].astype("<f4").tobytes()).hexdigest()
                    query_vectors.append({"id": query["id"], "query": text, "vector_sha256": vector_hash,
                                          "embedding": vectors[text].tolist()})
                    # Counterbalance cache warming: each mode goes first equally
                    # often (within one query) rather than always favoring one.
                    offset = query_index % len(modes)
                    order = modes[offset:] + modes[:offset]
                    report["execution_order"].append({"id": query["id"], "modes": list(order)})
                    for execution_index, mode in enumerate(order):
                        retrieval_started = time.perf_counter()
                        results = retrieval.search(
                            text, connection=connection, embed=lambda _text: vectors[_text],
                            provider=query.get("provider"), source_type=query.get("source_type", "external"),
                            collections=collections, limit=limit, mode=mode, candidates=candidates, rrf_k=rrf_k,
                        )
                        elapsed = time.perf_counter() - retrieval_started
                        record = {"id": query["id"], "query": text, "split": query["split"], "mode": mode,
                                  "provider": query.get("provider"), "source_type": query.get("source_type"),
                                  "category": query.get("category"), "execution_position": execution_index + 1,
                                  "query_vector_sha256": vector_hash,
                                  "expected_evidence": query["expected_evidence"], **score_query(query, results),
                                  "retrieval_seconds": elapsed, "results": [asdict(result) for result in results]}
                        # The shared cost is attached once, not counted once per mode.
                        if execution_index == 0:
                            record["embedding_seconds"] = embedding_seconds
                        report["queries"].append(record)
                    write_json(output / "run.json", report)
                for mode in modes:
                    metrics[mode] = aggregate([record for record in report["queries"] if record["mode"] == mode])
                    if live is not None:
                        for name, value in metrics[mode].items():
                            live.log_metric(f"{mode}/{name}", value)
                metrics["embedding_calls"] = report["embedding_calls"]
                metrics["embedding_seconds"] = report["embedding_seconds"]
                if live is not None:
                    live.log_metric("embedding_calls", report["embedding_calls"])
                    live.log_metric("embedding_seconds", report["embedding_seconds"])
        report["success"] = True
    except Exception as error:
        report["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        report["query_vectors_file"] = "query-embeddings.json"
        write_json(output / report["query_vectors_file"], {
            "embedding_model": config.EMBEDDING_MODEL, "dimensions": config.EMBEDDING_DIMENSIONS,
            "vector_hash_format": "sha256 of IEEE754 float32 little-endian bytes", "queries": query_vectors,
        })
        report["query_vectors_sha256"] = sha256(output / report["query_vectors_file"])
        report["finished_at"] = datetime.now(UTC).isoformat()
        report["seconds"] = time.perf_counter() - started
        write_json(output / "run.json", report)
        write_json(output / "metrics.json", metrics)
        write_html(output, report, metrics)
    return report
