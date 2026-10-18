"""Live smoke checks; reads Cloud SQL/GCS and embeds a few test questions."""
import hashlib
import json
import time

import numpy as np
from google.cloud import storage

from common import DIMENSIONS, MODEL, PROJECT, REPO, ROOT, TENANT, connect, log
from ingest import chunk_document
from search import search


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def main():
    started = time.monotonic()
    manifest = json.loads((ROOT / "docs/sources.json").read_text())
    with connect() as connection:
        documents = connection.execute(
            "SELECT * FROM documents WHERE tenant_id = %s AND repo_id = %s AND is_current",
            (TENANT, REPO),
        ).fetchall()
        chunks = connection.execute(
            """SELECT c.* FROM chunks c JOIN documents d ON d.id = c.document_id
            WHERE d.tenant_id = %s AND d.repo_id = %s AND d.is_current""",
            (TENANT, REPO),
        ).fetchall()
    require(len(documents) == len(manifest), "Unexpected current document count")
    require({d["source_uri"] for d in documents} == {s["source_uri"] for s in manifest}, "Source manifest mismatch")
    require(bool(chunks), "No chunks ingested")
    require({d["id"] for d in documents} == {c["document_id"] for c in chunks}, "A document has no chunks")
    for chunk in chunks:
        vector = np.asarray(chunk["embedding"].to_numpy())
        require(vector.shape == (DIMENSIONS,), "Wrong vector dimensions")
        require(np.isfinite(vector).all() and np.linalg.norm(vector) > 0, "Invalid embedding")
        require(chunk["embedding_model"] == MODEL, "Mixed embedding models")
    log(f"PASS: {len(documents)} current documents, {len(chunks)} valid {DIMENSIONS}-dimensional chunks")

    client = storage.Client(project=PROJECT)
    for document in documents:
        bucket_name, object_name = document["raw_uri"][5:].split("/", 1)
        raw = client.bucket(bucket_name).blob(object_name).download_as_bytes(timeout=20)
        require(hashlib.sha256(raw).hexdigest() == document["metadata"]["content_hash"], "Snapshot content hash mismatch")
    log("PASS: all raw snapshots exist and match their recorded hashes")

    # A long section must split without cutting a fenced example or treating
    # its '# example' line as a real Markdown heading.
    example = "```python\n# example\nprint('hello')\n```"
    synthetic = "# Long section\n\n" + ("A paragraph about repository storage. " * 100 + "\n\n") * 4 + example
    pieces = list(chunk_document(synthetic))
    require(len(pieces) > 1, "Large section was not split")
    require(sum(example in body for _, body in pieces) == 1, "Code example was split")
    log("PASS: long-section splitting preserves fenced code")

    long_example = "```python\n" + "".join(f"print({number})\n" for number in range(700)) + "```"
    code_pieces = [body for _, body in chunk_document("# Example\n\n" + long_example) if "print(" in body]
    require(len(code_pieces) > 1, "Oversized code example was not split")
    require(all(body.count("```") == 2 and "```python" in body for body in code_pieces), "Code continuation lost balanced fences")
    for number in range(700):
        require(sum(f"print({number})" in body.splitlines() for body in code_pieces) == 1, "Code line was lost or duplicated")
    log("PASS: oversized code continuations retain fences and every code line")

    cases = [
        ("Where does Bridgewatch store uploaded repositories?", "internal", "docs/internal/architecture.md", "/data/repos"),
        ("What does the POST /repos endpoint return?", "internal", "docs/internal/backend-api.md", "repo_id"),
        ("What parameters can I provide when creating a Stripe customer?", "external", "https://docs.stripe.com/api/customers/create.md", "email"),
        ("How does Stripe API versioning work?", "external", "https://docs.stripe.com/api/versioning.md", "version"),
    ]
    for query, source, expected_uri, expected_text in cases:
        rows = search(query, source)
        require(bool(rows), f"No results: {query}")
        require(all(row["source_type"] == source for row in rows), "Source filtering failed")
        require(any(row["source_uri"] == expected_uri and expected_text in row["content"] for row in rows), f"Expected evidence missing: {query}")
        log(f"PASS retrieval: {query}")
    require(not search("repository storage", tenant="__verification_nonexistent_tenant__"), "Tenant filtering failed")
    require(not search("repository storage", repo="__verification_nonexistent_repo__"), "Repository filtering failed")
    log(f"All verification checks passed in {time.monotonic() - started:.2f}s")


if __name__ == "__main__":
    main()
