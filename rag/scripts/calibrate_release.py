"""Fit the cosine rejection boundary on dev questions and validate the serving index."""
import hashlib
import json
import os
import time
from functools import lru_cache
from pathlib import Path

import psycopg
from stress_retrieval import choose_cutoff

from bridgewatch_rag import config, evaluation, retrieval, snapshots

# Regression floors chosen from the recorded 12-package BGE baseline.
FLOORS = {"complete_evidence_at_5": 0.60, "hit_at_1": 0.60, "answerable_coverage": 0.90}


def main():
    directory = Path("/app/.k8s-corpus")
    manifest = directory / "manifest.json"
    labels = directory / "questions.json"
    questions = json.loads(labels.read_text())
    collection, = config.SEARCH_COLLECTIONS
    seen = set()
    for q in questions:
        if q["split"] not in {"dev", "test"} or q["query"] in seen:
            raise ValueError("Duplicate question or invalid evaluation split")
        seen.add(q["query"])
    with psycopg.connect("") as db:
        for doc in snapshots.load_manifest(manifest):
            # Source bytes are also in the serving image. A Job-local file
            # would become inaccessible as soon as its pod is collected.
            db.execute("UPDATE documents SET raw_uri=%s WHERE tenant_id=%s AND repo_id=%s AND source_uri=%s",
                       ((directory / doc["snapshot_path"]).as_uri(), config.TENANT_ID, collection, doc["source_uri"]))
            if doc.get("is_current") is False:
                db.execute("UPDATE documents SET is_current=false WHERE tenant_id=%s AND repo_id=%s AND source_uri=%s",
                           (config.TENANT_ID, collection, doc["source_uri"]))
    embed = lru_cache(maxsize=None)(retrieval.embed_query)
    with retrieval.connect() as db:
        for q in questions:
            for evidence in q["expected_evidence"]:
                rows = db.execute("SELECT c.content FROM chunks c JOIN documents d ON d.id=c.document_id "
                                  "WHERE tenant_id=%s AND repo_id=%s AND source_uri=%s",
                                  (config.TENANT_ID, collection, evidence["source_uri"])).fetchall()
                if not any(all(evaluation.normalized(a) in evaluation.normalized(row[0]) for a in evidence["contains"])
                           for row in rows):
                    raise ValueError(f"Gold evidence missing from index: {q['query']}")

        def score(q, cutoff):
            start = time.monotonic()
            hits = retrieval.search(q["query"], connection=db, embed=embed, source_type=None,
                                    min_similarity=cutoff, **q.get("scope", {}))
            return {"query": q["query"], "cutoff": cutoff, **evaluation.score_query(q, hits),
                    "retrieval_seconds": time.monotonic() - start, "citations": [h.source_uri for h in hits]}

        train = [score(q, cutoff) for q in questions if q["split"] == "dev"
                 for cutoff in [None, *[i / 20 for i in range(6, 20)]]]
        cutoff = choose_cutoff(train)
        test = [score(q, cutoff) for q in questions if q["split"] == "test"]
    metrics = evaluation.aggregate(test)
    passed = (len({row["answerable"] for row in train}) == 2 and cutoff is not None
              and metrics["answerable_count"] >= 13 and metrics["unanswerable_count"] >= 3
              and metrics["false_accept_rate"] == 0 and all(metrics[k] >= v for k, v in FLOORS.items()))
    result = {"revision": os.environ["SOURCE_COMMIT"], "model": config.EMBEDDING_MODEL,
              "corpus_sha256": snapshots.corpus_fingerprint(manifest),
              "labels_sha256": hashlib.sha256(labels.read_bytes()).hexdigest(), "cutoff": cutoff,
              "metrics": metrics, "held_out": test, "passed": passed}
    print("RELEASE_REPORT=" + json.dumps(result, allow_nan=False), flush=True)
    if not passed:
        raise SystemExit("Candidate failed the held-out retrieval gate")


if __name__ == "__main__":
    main()
