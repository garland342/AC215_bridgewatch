import argparse
import hashlib
import json
import re
import subprocess
import time
from datetime import datetime, timezone
from functools import lru_cache
from urllib.request import Request, urlopen

import tiktoken
from google.api_core.retry import Retry
from google.cloud import storage
from psycopg.types.json import Jsonb

from common import BUCKET, MODEL, PROJECT, REPO, ROOT, TENANT, connect, embed, log


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def tokenizer():
    return tiktoken.get_encoding("cl100k_base")


def split_sections(text):
    """Split Markdown headings while retaining fenced code blocks."""
    context = []
    lines = []
    fenced = False
    for line in text.splitlines():
        heading = re.match(r"^(#{1,6})\s+(.+)", line) if not fenced else None
        if heading:
            if lines:
                yield " > ".join(context), "\n".join(lines).strip()
            level = len(heading.group(1))
            context = context[:level - 1]
            context.append(heading.group(2))
            lines = [line]
        else:
            lines.append(line)
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
    if lines:
        yield " > ".join(context), "\n".join(lines).strip()


def chunk_document(text):
    for section, body in split_sections(text):
        # Split large sections at paragraph boundaries, never inside fences.
        blocks, lines, fence = [], [], None
        for line in body.splitlines():
            marker = re.match(r"^\s*(`{3,}|~{3,})", line)
            if marker:
                delimiter = marker.group(1)
                if fence is None:
                    fence = delimiter
                elif delimiter[0] == fence[0] and len(delimiter) >= len(fence):
                    fence = None
            if not line.strip() and fence is None:
                if lines:
                    blocks.append("\n".join(lines))
                    lines = []
            else:
                lines.append(line)
        if lines:
            blocks.append("\n".join(lines))

        passage = ""
        for block in blocks:
            if len(tokenizer().encode(block)) > 1400:
                raise ValueError(f"Oversized paragraph/code example in {section!r}; subdivide it manually.")
            candidate = f"{passage}\n\n{block}" if passage else block
            if passage and len(tokenizer().encode(candidate)) > 700:
                yield section, passage
                passage = block
            else:
                passage = candidate
        if passage:
            yield section, passage


def read_source(source):
    if source["source_type"] == "external":
        request = Request(source["source_uri"], headers={"User-Agent": "Bridgewatch-doc-ingestion/0.1"})
        with urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8")
    return (ROOT / source["source_uri"]).read_text(encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description="Ingest documentation with stage timings.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect chunks without database, bucket, or embedding writes.")
    args = parser.parse_args()
    manifest = json.loads((ROOT / "docs/sources.json").read_text(encoding="utf-8"))
    repo_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    log(f"Preparing {len(manifest)} sources; model={MODEL}; dry_run={args.dry_run}")
    prepared = []
    for source in manifest:
        started = time.monotonic()
        log(f"Reading {source['title']}")
        text = read_source(source)
        if not text.strip():
            raise ValueError(f"Empty source: {source['source_uri']}")
        pieces = list(chunk_document(text))
        metadata = {
            **source,
            "repo_commit": repo_commit if source["source_type"] == "internal" else None,
            "content_hash": digest(text),
        }
        if source["source_type"] == "external":
            metadata["retrieved_at"] = datetime.now(timezone.utc).isoformat()
        metadata["chunker_version"] = "markdown-paragraphs-v1"
        identity = {"source": source, "repo_commit": metadata["repo_commit"], "content_hash": metadata["content_hash"], "model": MODEL, "chunker_version": metadata["chunker_version"]}
        document_id = digest(f"{TENANT}:{REPO}:" + json.dumps(identity, sort_keys=True))
        prepared.append((source, text, pieces, metadata, document_id))
        log(f"Prepared {len(pieces)} chunks in {time.monotonic() - started:.2f}s")
    if args.dry_run:
        log(f"Dry run complete: {sum(len(item[2]) for item in prepared)} chunks")
        return

    bucket = storage.Client(project=PROJECT).bucket(BUCKET)
    log("Connecting to PostgreSQL")
    embedded = reused = 0
    with connect() as connection:
        log("Database connected")
        for source, text, pieces, metadata, document_id in prepared:
            # Complete remote requests before acquiring database write locks.
            rows = []
            for position, (section, passage) in enumerate(pieces):
                embedding_input = f"{source['title']}\nSection: {section}\n\n{passage}"
                input_hash = digest(embedding_input)
                cached = connection.execute(
                    """SELECT c.embedding FROM chunks c
                    JOIN documents d ON d.id = c.document_id
                    WHERE d.tenant_id = %s AND c.embedding_model = %s
                      AND c.input_hash = %s LIMIT 1""",
                    (TENANT, MODEL, input_hash),
                ).fetchone()
                started = time.monotonic()
                if cached:
                    vector = cached["embedding"]
                    reused += 1
                    action = "Reused"
                else:
                    log(f"Embedding {source['title']} [{position + 1}/{len(pieces)}]: {section}")
                    vector = embed(embedding_input, "RETRIEVAL_DOCUMENT")
                    embedded += 1
                    action = "Embedded"
                rows.append((document_id, position, f"Section: {section}\n\n{passage}", input_hash, MODEL, vector))
                log(f"{action} chunk {position + 1}/{len(pieces)} in {time.monotonic() - started:.2f}s")
            object_name = f"raw/{TENANT}/{REPO}/{document_id}.md"
            log(f"Saving raw snapshot: {source['title']}")
            bucket.blob(object_name).upload_from_string(text, content_type="text/markdown", timeout=30, retry=Retry(deadline=45))
            # Commit each document atomically so later failures preserve progress.
            with connection.transaction():
                connection.execute(
                    """UPDATE documents SET is_current = FALSE
                    WHERE tenant_id = %s AND repo_id = %s AND source_uri = %s""",
                    (TENANT, REPO, source["source_uri"]),
                )
                connection.execute(
                    """INSERT INTO documents (
                        id, tenant_id, repo_id, source_uri, source_type,
                        metadata, raw_uri, is_current
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE)
                    ON CONFLICT (id) DO UPDATE
                    SET is_current = TRUE, metadata = EXCLUDED.metadata""",
                    (document_id, TENANT, REPO, source["source_uri"], source["source_type"], Jsonb(metadata), f"gs://{BUCKET}/{object_name}"),
                )
                with connection.cursor() as cursor:
                    cursor.executemany(
                        """INSERT INTO chunks (
                            document_id, position, content, input_hash,
                            embedding_model, embedding
                        ) VALUES (%s, %s, %s, %s, %s, %s)
                        ON CONFLICT (document_id, position) DO NOTHING""", rows,
                    )
            log(f"Committed {source['title']}")
    log(f"Ingestion complete: {embedded} embedded, {reused} reused")


if __name__ == "__main__":
    main()
