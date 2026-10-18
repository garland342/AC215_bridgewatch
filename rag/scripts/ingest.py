import argparse
import hashlib
import json
import re
import subprocess
import time
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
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


def split_lines(block, limit):
    """Cut an oversized block between lines into pieces of at most ``limit`` tokens.

    Lines stay whole (a list item is never cut), except a single line longer
    than ``limit``, which is cut by tokens as a last resort. A fenced code block
    split this way loses its fence in all but the first and last piece.
    """
    pieces, lines = [], []
    for line in block.splitlines():
        if len(tokenizer().encode(line)) > limit:
            if lines:
                pieces.append("\n".join(lines))
                lines = []
            tokens = tokenizer().encode(line)
            pieces.extend(tokenizer().decode(tokens[i:i + limit]) for i in range(0, len(tokens), limit))
            continue
        candidate = "\n".join(lines + [line])
        if lines and len(tokenizer().encode(candidate)) > limit:
            pieces.append("\n".join(lines))
            lines = [line]
        else:
            lines.append(line)
    if lines:
        pieces.append("\n".join(lines))
    return pieces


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

        # Oversized blocks (over 1400 tokens) can't be subdivided by hand in
        # upstream files, e.g. a long list without blank lines in a changelog,
        # so they are cut between lines instead. Blocks within the limit, which
        # includes every hand-written source so far, are unaffected.
        pieces = []
        for block in blocks:
            if len(tokenizer().encode(block)) > 1400:
                pieces.extend(split_lines(block, 700))
            else:
                pieces.append(block)

        passage = ""
        for block in pieces:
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


# Formats with a chunker. Entries without a "format" (docs/sources.json) are Markdown.
# Generated manifests also list OpenAPI specs ("openapi_json"); those are skipped
# until a spec chunker exists.
SUPPORTED_FORMATS = {"markdown"}


def mark_versions(connection, repo, source, document_id):
    """Retire superseded versions; return whether this document is the current version.

    Hand-written sources have one version per source_uri: the newest ingest wins.
    Generated entries pin source_uri to a commit, so each version has its own URI;
    they are grouped by document_key instead, and the latest committed_at wins
    regardless of ingestion order (a backfilled older version stays non-current).
    Call inside the document's transaction.
    """
    key = source.get("document_key")
    if key is None:
        connection.execute(
            """UPDATE documents SET is_current = FALSE
            WHERE tenant_id = %s AND repo_id = %s AND source_uri = %s""",
            (TENANT, repo, source["source_uri"]),
        )
        return True
    # ISO 8601 UTC timestamps in one format compare correctly as text.
    newest_other = connection.execute(
        """SELECT max(metadata->>'committed_at') AS newest FROM documents
        WHERE tenant_id = %s AND repo_id = %s AND metadata->>'document_key' = %s AND id <> %s""",
        (TENANT, repo, key, document_id),
    ).fetchone()["newest"]
    if newest_other is not None and newest_other > source["committed_at"]:
        return False
    connection.execute(
        """UPDATE documents SET is_current = FALSE
        WHERE tenant_id = %s AND repo_id = %s AND metadata->>'document_key' = %s AND id <> %s""",
        (TENANT, repo, key, document_id),
    )
    return True


def main():
    parser = argparse.ArgumentParser(description="Ingest documentation with stage timings.")
    parser.add_argument("--dry-run", action="store_true", help="Inspect chunks without database, bucket, or embedding writes.")
    parser.add_argument("--manifest", type=Path, help="Sources to ingest (default: docs/sources.json), e.g. a monitor manifest.")
    parser.add_argument("--repo-id", help="Repository scope for the documents (default: REPO_ID). Required with --manifest.")
    args = parser.parse_args()
    repo = args.repo_id or REPO
    if args.manifest is not None and (args.repo_id is None or args.repo_id == REPO):
        # Generated manifests must not land in the docs/sources.json scope:
        # verify.py expects that scope to match docs/sources.json exactly.
        parser.error(f"--manifest requires --repo-id, different from REPO_ID ({REPO!r}), e.g. --repo-id upstream-monitor")
    manifest = json.loads((args.manifest or ROOT / "docs/sources.json").read_text(encoding="utf-8"))
    for source in manifest:
        # Versioned entries are ordered by committed_at (see the transaction below).
        if "document_key" in source and not isinstance(source.get("committed_at"), str):
            raise ValueError(f"{source['source_uri']}: entries with a document_key need committed_at")
    skipped = [source for source in manifest if source.get("format", "markdown") not in SUPPORTED_FORMATS]
    if skipped:
        formats = ", ".join(sorted({source["format"] for source in skipped}))
        log(f"Skipping {len(skipped)} sources without a chunker ({formats})")
        manifest = [source for source in manifest if source.get("format", "markdown") in SUPPORTED_FORMATS]
    repo_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    log(f"Preparing {len(manifest)} sources; model={MODEL}; repo={repo}; dry_run={args.dry_run}")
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
        document_id = digest(f"{TENANT}:{repo}:" + json.dumps(identity, sort_keys=True))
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
            object_name = f"raw/{TENANT}/{repo}/{document_id}.md"
            log(f"Saving raw snapshot: {source['title']}")
            bucket.blob(object_name).upload_from_string(text, content_type="text/markdown", timeout=30, retry=Retry(deadline=45))
            # Commit each document atomically so later failures preserve progress.
            with connection.transaction():
                is_current = mark_versions(connection, repo, source, document_id)
                connection.execute(
                    """INSERT INTO documents (
                        id, tenant_id, repo_id, source_uri, source_type,
                        metadata, raw_uri, is_current
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE
                    SET is_current = EXCLUDED.is_current, metadata = EXCLUDED.metadata""",
                    (document_id, TENANT, repo, source["source_uri"], source["source_type"], Jsonb(metadata), f"gs://{BUCKET}/{object_name}", is_current),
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
