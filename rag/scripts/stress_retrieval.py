"""Benchmark production search SQL on nested, hash-verified real corpora in temporary tables."""
import argparse
import hashlib
import json
import math
import re
import statistics
import subprocess
import time
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, urlopen

import psycopg
from ingest import chunk_document, embedding_input
from pgvector.psycopg import register_vector
from psycopg.types.json import Jsonb

from bridgewatch_rag import config, evaluation, local_models, retrieval
from bridgewatch_rag.dependencies import extract_dependencies
from bridgewatch_rag.documents import source_format

DATA = evaluation.ROOT / "data/rag-stress"
LOCAL_MODEL = local_models.EMBEDDER


def materialize(source, cache):
    uri = source["source_uri"]
    if uri.startswith("https://"):
        target = cache / source["sha256"]
        if target.exists():
            data = target.read_bytes()
        else:
            with urlopen(Request(uri, headers={"User-Agent": "bridgewatch-evaluation"}), timeout=30) as response:
                data = response.read()
    elif revision := source.get("git_revision"):
        data = subprocess.check_output(["git", "show", f"{revision}:{uri}"], cwd=evaluation.ROOT)
    else:
        data = (evaluation.ROOT / uri).read_bytes()
    if hashlib.sha256(data).hexdigest() != source["sha256"]:
        raise ValueError(f"Source hash mismatch: {uri}")
    if uri.startswith("https://") and not target.exists():
        target.write_bytes(data)
    return data


def add_document(db, model, name, source, metadata, cache):
    uri = source["source_uri"]
    text = materialize(source, cache).decode("utf-8")
    passages = list(chunk_document(text, source_format(source)))
    texts = [embedding_input(metadata, section, body) for section, body in passages]
    kind = "external" if uri.startswith("https://") else "internal"
    db.execute("""INSERT INTO pg_temp.documents
        (id, tenant_id, repo_id, source_uri, source_type, metadata, raw_uri,is_current)
        VALUES (%s,%s,'stress',%s,%s,%s,%s,%s)""",
        (name, config.TENANT_ID, uri, kind, Jsonb(metadata), uri, source.get("is_current", True)))
    content = [f"Section: {section}\n\n{body}" for section, body in passages]
    vectors = model.passage_embed(texts, batch_size=8)
    with db.cursor() as cur:
        cur.executemany("INSERT INTO pg_temp.chunks (document_id,position,content,input_hash,embedding_model,embedding) "
                        "VALUES (%s,%s,%s,%s,%s,%s)",
                        ((name, i, chunk, hashlib.sha256(text.encode()).hexdigest(), LOCAL_MODEL, vector)
                         for i, (chunk, text, vector) in enumerate(zip(content, texts, vectors, strict=True))))
    return content


def choose_cutoff(dev):
    """Maximize mean of complete evidence on positives and rejection on negatives; ties favor recall."""
    if not any(r["answerable"] for r in dev) or all(r["answerable"] for r in dev):
        return None
    return max({r["cutoff"] for r in dev}, key=lambda cut: (
        statistics.mean(r["complete_evidence_at_5"] for r in dev if r["cutoff"] == cut and r["answerable"]) +
        statistics.mean(r["result_count"] == 0 for r in dev if r["cutoff"] == cut and not r["answerable"]),
        -(-1 if cut is None else cut)))


def run(args):
    from fastembed import TextEmbedding

    packages = json.loads((args.data / "upstreams.json").read_text())
    packages.extend(json.loads((args.data / "distractors.json").read_text()))
    extras = json.loads((args.data / "additional.json").read_text())
    questions = [json.loads(line) for line in (args.data / "questions.jsonl").read_text().splitlines()]
    if args.levels != sorted(set(args.levels)) or not 1 <= args.levels[0] <= args.levels[-1] <= len(packages):
        raise ValueError("levels must be increasing unique package counts within the supplied catalog")
    args.cache.mkdir(parents=True, exist_ok=True)
    for source in [p["document"] for p in packages[:args.levels[-1]]] + [s for s in extras if s["tier"] <= args.levels[-1]]:
        materialize(source, args.cache)
    model = TextEmbedding(LOCAL_MODEL, threads=args.threads)
    config.EMBEDDING_MODEL = LOCAL_MODEL  # same model tag at index and query time in this CLI
    inputs = {}
    for package in packages[:args.levels[-1]]:
        if "manifest" not in package:
            continue
        with TemporaryDirectory() as tmp:
            source = package["manifest"]
            (Path(tmp) / Path(source["source_uri"]).name).write_bytes(materialize(source, args.cache))
            inputs[package["name"]] = extract_dependencies(Path(tmp))
    texts = list(dict.fromkeys([q["query"] for q in questions] +
                   [dep.query for dependencies in inputs.values() for dep in dependencies]))
    started = time.perf_counter()
    vectors = dict(zip(texts, model.query_embed(texts, batch_size=8), strict=True))
    report = {"started_at": datetime.now(UTC).isoformat(), "fastembed": version("fastembed"),
              "code_sha256": evaluation.code_fingerprint(), "model": LOCAL_MODEL, "model_files": {}, "query_embedding_seconds": time.perf_counter() - started,
              "query_vectors": len(vectors), "stages": [], "dataset_sha256": {
                  file: evaluation.sha256(args.data / file) for file in ("upstreams.json", "additional.json", "questions.jsonl", "distractors.json")}}
    onnx = model.model.model_description.model_file
    model_dir = model.model._model_dir
    for file in (onnx, "tokenizer.json"):
        report["model_files"][file] = evaluation.sha256(Path(model_dir) / file)
    if args.rerank:
        from fastembed.rerank.cross_encoder import TextCrossEncoder
        reranker = TextCrossEncoder("Xenova/ms-marco-MiniLM-L-6-v2", threads=args.threads)
        report["reranker"] = reranker.model_name
    indexed, uris = {}, {}
    # Temporary relations shadow public ones only on this connection. Never modify the serving corpus.
    with psycopg.connect("", autocommit=True) as db:
        register_vector(db)
        report["postgres_version"] = db.info.server_version
        report["pgvector"] = db.execute("SELECT extversion FROM pg_extension WHERE extname='vector'").fetchone()[0]
        for table in ("documents", "chunks"):
            db.execute(f"CREATE TEMP TABLE {table} (LIKE public.{table} INCLUDING ALL)")
        for level, package in enumerate(packages[:args.levels[-1]], 1):
            docs = [(package["name"], package["document"], {"title": package["name"], "provider": package["name"],
                     "commit_sha": package.get("commit_sha"), "sdk_version": package["ref"].removeprefix("v"), "packages": [{"ecosystem": package["ecosystem"], "name": package["name"]}]})]
            docs += [(e["name"], e, {"title": e["name"], "provider": e.get("provider", e["name"]),
                     "sdk_version": e.get("sdk_version"), "commit_sha": e.get("commit_sha")}) for e in extras if e["tier"] == level]
            for name, source, metadata in docs:
                indexed[name] = add_document(db, model, name, source, metadata, args.cache)
                uris[name] = source["source_uri"]
            if level not in args.levels:
                continue
            print(f"Scoring {level} upstream packages, {len(indexed)} documents", flush=True)
            def search(text, cutoff=None, **kw):
                return retrieval.search(text, connection=db, embed=vectors.__getitem__, collections=["stress"],
                                        source_type=None, min_similarity=cutoff, mode="hybrid", candidates=50, rrf_k=60, **kw)
            stage = {"packages": level, "documents": len(indexed), "chunks": sum(map(len, indexed.values())),
                     "cases": [], "repositories": []}
            for q in questions:
                if not q["evidence"].keys() <= indexed.keys():
                    continue
                labels = []
                for name, anchors in q["evidence"].items():
                    if not any(all(evaluation.normalized(a) in evaluation.normalized(c) for a in anchors) for c in indexed[name]):
                        raise ValueError(f"Evidence missing from one actual chunk: {name}, {anchors}")
                    labels.append({"source_uri": uris[name], "contains": anchors})
                # Tune on development cases only. Execute the serving SQL at every operating point.
                cuts = [None, *[i / 20 for i in range(6, 20)]] if q["split"] == "dev" else [None]
                for cutoff in cuts:
                    started = time.perf_counter()
                    hits = search(q["query"], cutoff, **q.get("scope", {}))
                    stage["cases"].append({**q, "cutoff": cutoff, "retrieval_seconds": time.perf_counter() - started,
                        **evaluation.score_query({"expected_evidence": labels}, hits),
                        "citations": [h.source_uri for h in hits]})
            cutoff = choose_cutoff([r for r in stage["cases"] if r["split"] == "dev"])
            baseline = [r for r in stage["cases"] if r["split"] == "test"]
            reranked = []
            selected = []
            scoped = []
            for r in baseline:
                labels = [{"source_uri": uris[name], "contains": anchors} for name, anchors in r["evidence"].items()]
                started = time.perf_counter()
                hits = search(r["query"], cutoff, **r.get("scope", {}))
                selected.append({**r, "cutoff": cutoff, "retrieval_seconds": time.perf_counter() - started,
                    **evaluation.score_query({"expected_evidence": labels}, hits), "citations": [h.source_uri for h in hits]})
                if args.rerank:
                    started = time.perf_counter()
                    pool = search(r["query"], limit=15, **r.get("scope", {}))
                    best = local_models.rerank(r["query"], pool, 5, model=reranker)
                    reranked.append({**r, "retrieval_seconds": time.perf_counter() - started,
                        **evaluation.score_query({"expected_evidence": labels}, best), "citations": [h.source_uri for h in best]})
                named = [p for p in packages[:level] if re.search(r"\b" + re.escape(p["name"]) + r"\b", r["query"], re.I)]
                filters = {"package_name": named[0]["name"], "ecosystem": named[0]["ecosystem"]} if len(named) == 1 and not r.get("scope") else {}
                started = time.perf_counter()
                hits = search(r["query"], **filters, **r.get("scope", {}))
                scoped.append({**r, "filters": filters, "retrieval_seconds": time.perf_counter() - started,
                    **evaluation.score_query({"expected_evidence": labels}, hits), "citations": [h.source_uri for h in hits]})
            if reranked:
                stage["reranked"] = evaluation.aggregate(reranked)
                stage["reranked_cases"] = reranked
            stage["explicit_package"] = evaluation.aggregate(scoped)
            stage["scoped_cases"] = scoped
            fixed = [r for r in baseline if set(r["evidence"]) <= {"requests", "architecture"}]
            stage["fixed_cohort"] = evaluation.aggregate(fixed)
            stage.update(cutoff=cutoff, baseline=evaluation.aggregate(baseline), gated=evaluation.aggregate(selected),
                         gated_cases=selected)
            for p in packages[:level]:
                if p["name"] not in inputs:
                    continue
                deps = inputs[p["name"]]
                times, covered = [], 0
                for dep in deps:
                    started = time.perf_counter()
                    hits = search(dep.query, package_name=dep.name, ecosystem=dep.ecosystem)
                    times.append(time.perf_counter()-started)
                    covered += bool(hits)
                stage["repositories"].append({"repository": p["repository"], "declared": len(deps), "with_passages": covered,
                    "sql_p95_ms": 1000 * sorted(times)[math.ceil(.95 * len(times))-1] if times else None})
            report["stages"].append(stage)
            args.output.parent.mkdir(parents=True, exist_ok=True)
            evaluation.write_json(args.output.with_suffix(".partial.json"), report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--levels", nargs="+", type=int, default=[1, 4, 8, 12])
    parser.add_argument("--rerank", action="store_true", help="Additionally score a cross-encoder on the first 15 candidates")
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--cache", type=Path, default=evaluation.ROOT / "rag/artifacts/stress-cache")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = run(args)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    evaluation.write_json(args.output, report)
    args.output.with_suffix(".partial.json").unlink(missing_ok=True)


if __name__ == "__main__":
    main()
