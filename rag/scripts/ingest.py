import argparse
import hashlib
import json
import re
import time
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from urllib.request import Request, urlopen

import tiktoken
from common import BUCKET, MODEL, PROJECT, REPO, ROOT, TENANT, connect, embed, log, source_commit
from google.api_core.retry import Retry
from google.cloud import storage
from psycopg.types.json import Jsonb

from bridgewatch_rag.documents import FORMATS, document_sections, source_format
from bridgewatch_rag.snapshots import read_snapshot

CHUNKER_VERSION = "markdown-paragraphs-v3"


def embedding_input(source, section, passage):
    """Release labels belong in metadata, not the cache key of unchanged text."""
    context = source.get("document_key") or source["title"]
    return f"{context}\nSection: {section}\n\n{passage}"


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@lru_cache(maxsize=1)
def tokenizer():
    return tiktoken.get_encoding("cl100k_base")


def split_sections(text):
    """Split Markdown headings while retaining fenced code blocks."""
    context = []
    lines = []
    fence = None
    for line in text.splitlines():
        if fence is not None:
            lines.append(line)
            if closes_fence(line, fence):
                fence = None
            continue
        marker = re.match(r"^\s*(`{3,}|~{3,})", line)
        if marker:
            fence = marker.group(1)
        heading = re.match(r"^(#{1,6})\s+(.+)", line) if fence is None else None
        if heading:
            if lines:
                yield " > ".join(title for _, title in context), "\n".join(lines).strip()
            level = len(heading.group(1))
            context = [(depth, title) for depth, title in context if depth < level]
            context.append((level, heading.group(2)))
            lines = [line]
        else:
            lines.append(line)
    if lines:
        yield " > ".join(title for _, title in context), "\n".join(lines).strip()


def closes_fence(line, fence):
    marker = line.strip()
    return len(marker) >= len(fence) and set(marker) == {fence[0]}


def split_long_line(line, limit):
    """Cut only on Unicode character boundaries; token decoding can corrupt UTF-8."""
    while len(tokenizer().encode(line)) > limit:
        low, high = 0, len(line)
        while low < high:
            middle = (low + high + 1) // 2
            if len(tokenizer().encode(line[:middle])) <= limit:
                low = middle
            else:
                high = middle - 1
        if low == 0:
            raise ValueError("Token budget is too small for one Unicode character")
        yield line[:low]
        line = line[low:]
    if line:
        yield line


def split_lines(block, limit):
    """Cut an oversized block between lines into pieces of at most ``limit`` tokens.

    Oversized individual lines are split only at Unicode character boundaries.
    """
    pieces, lines = [], []
    for line in block.splitlines():
        if len(tokenizer().encode(line)) > limit:
            if lines:
                pieces.append("\n".join(lines))
                lines = []
            pieces.extend(split_long_line(line, limit))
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


def split_oversized_block(block, limit=700):
    """Wrap every code continuation in balanced fences with its language label."""
    lines = block.splitlines()
    opening = re.match(r"^\s*(`{3,}|~{3,})(.*)$", lines[0])
    if opening is None:
        return split_lines(block, limit)
    fence = opening.group(1)
    if len(lines) < 2 or not closes_fence(lines[-1], fence):
        raise ValueError("Cannot split an unclosed fenced code example")
    prefix = lines[0]
    budget = limit - len(tokenizer().encode(prefix + "\n\n" + fence)) - 16
    if budget <= 0:
        raise ValueError("Fence metadata exceeds the chunk budget")
    return [
        f"{prefix}\n{part}\n{fence}"
        for part in split_lines("\n".join(lines[1:-1]), budget)
    ]


def chunk_document(text, format="markdown"):
    if format != "markdown":
        for section, body in document_sections(text, format):
            if body.strip():
                for piece in split_lines(body, 700):
                    yield section, piece
        return
    for section, body in split_sections(text):
        # Split large sections at paragraph boundaries, never inside fences.
        blocks, lines, fence = [], [], None
        for line in body.splitlines():
            if fence is not None:
                if closes_fence(line, fence):
                    fence = None
            elif marker := re.match(r"^\s*(`{3,}|~{3,})", line):
                fence = marker.group(1)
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
                pieces.extend(split_oversized_block(block, 700))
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


def read_source(source, manifest_path=None):
    if "snapshot_path" in source or "sha256" in source:
        if manifest_path is None:
            raise ValueError("Frozen sources require their manifest path")
        return read_snapshot(source, manifest_path)
    if source["source_type"] == "external":
        request = Request(source["source_uri"], headers={"User-Agent": "Bridgewatch-doc-ingestion/0.1"})
        with urlopen(request, timeout=30) as response:
            return response.read().decode("utf-8")
    return (ROOT / source["source_uri"]).read_text(encoding="utf-8")


def mark_versions(connection, repo, source, document_id):
    """Retire superseded versions; return whether this document is the current version.

    Hand-written sources have one version per source_uri: the newest ingest wins.
    Generated entries pin source_uri to a commit, so each version has its own URI;
    they are grouped by document_key instead, and the latest committed_at wins
    regardless of ingestion order (a backfilled older version stays non-current).
    Call inside the document's transaction.
    """
    key = source.get("document_key")
    connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                       (json.dumps([TENANT, repo, key or source["source_uri"]]),))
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
    parser.add_argument("--raw-dir", type=Path, help="Persist original UTF-8 bytes locally instead of GCS")
    args = parser.parse_args()
    repo = args.repo_id or REPO
    if args.manifest is not None and (args.repo_id is None or args.repo_id == REPO):
        # Generated manifests must not land in the docs/sources.json scope:
        # verify.py expects that scope to match docs/sources.json exactly.
        parser.error(f"--manifest requires --repo-id, different from REPO_ID ({REPO!r}), e.g. --repo-id upstream-monitor")
    manifest_path = (args.manifest or ROOT / "docs/sources.json").resolve()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    for source in manifest:
        # Versioned entries are ordered by committed_at (see the transaction below).
        if "document_key" in source and not isinstance(source.get("committed_at"), str):
            raise ValueError(f"{source['source_uri']}: entries with a document_key need committed_at")
    skipped = [source for source in manifest if source_format(source) not in FORMATS]
    if skipped:
        formats = ", ".join(sorted({source_format(source) for source in skipped}))
        log(f"Skipping {len(skipped)} sources without a chunker ({formats})")
        manifest = [source for source in manifest if source_format(source) in FORMATS]
    repo_commit = source_commit()
    log(f"Preparing {len(manifest)} sources; model={MODEL}; repo={repo}; dry_run={args.dry_run}")
    prepared = []
    for source in manifest:
        started = time.monotonic()
        log(f"Reading {source['title']}")
        # Preserve the one-argument live-source interface used by existing
        # monitor integrations while frozen manifests resolve beside themselves.
        text = read_source(source, manifest_path) if "snapshot_path" in source or "sha256" in source else read_source(source)
        if not text.strip():
            raise ValueError(f"Empty source: {source['source_uri']}")
        fmt = source_format(source)
        pieces = list(chunk_document(text, fmt))
        if not pieces:
            raise ValueError(f"No indexable text in {source['source_uri']}")
        metadata = {
            **source,
            "repo_commit": repo_commit if source["source_type"] == "internal" else None,
            "content_hash": digest(text),
            "format": fmt,
        }
        if source["source_type"] == "external":
            metadata["retrieved_at"] = datetime.now(UTC).isoformat()
        metadata["chunker_version"] = CHUNKER_VERSION if fmt == "markdown" else "structured-documents-v1"
        identity = {"source": source, "repo_commit": metadata["repo_commit"], "content_hash": metadata["content_hash"], "model": MODEL, "chunker_version": metadata["chunker_version"]}
        document_id = digest(f"{TENANT}:{repo}:" + json.dumps(identity, sort_keys=True))
        prepared.append((source, text, pieces, metadata, document_id))
        log(f"Prepared {len(pieces)} chunks in {time.monotonic() - started:.2f}s")
    if args.dry_run:
        log(f"Dry run complete: {sum(len(item[2]) for item in prepared)} chunks")
        return

    if not args.raw_dir and (not PROJECT or not BUCKET):
        raise ValueError("GCP_PROJECT and DOCS_BUCKET are required to persist ingested documents")
    bucket = None if args.raw_dir else storage.Client(project=PROJECT).bucket(BUCKET)
    log("Connecting to PostgreSQL")
    embedded = reused = 0
    with connect() as connection:
        log("Database connected")
        for source, text, pieces, metadata, document_id in prepared:
            # Complete remote requests before acquiring database write locks.
            rows = []
            for position, (section, passage) in enumerate(pieces):
                text_to_embed = embedding_input(source, section, passage)
                input_hash = digest(text_to_embed)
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
                    vector = embed(text_to_embed, "RETRIEVAL_DOCUMENT")
                    embedded += 1
                    action = "Embedded"
                rows.append((document_id, position, f"Section: {section}\n\n{passage}", input_hash, MODEL, vector))
                log(f"{action} chunk {position + 1}/{len(pieces)} in {time.monotonic() - started:.2f}s")
            extension, mime = FORMATS[metadata["format"]]
            object_name = f"raw/{TENANT}/{repo}/{document_id}.{extension}"
            log(f"Saving raw snapshot: {source['title']}")
            if args.raw_dir:
                path = args.raw_dir.resolve() / f"{document_id}.{extension}"
                path.parent.mkdir(parents=True, exist_ok=True)
                from tempfile import NamedTemporaryFile
                with NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                    tmp.write(text.encode())
                Path(tmp.name).replace(path)
                raw_uri = path.as_uri()
            else:
                bucket.blob(object_name).upload_from_string(text, content_type=mime, timeout=30, retry=Retry(deadline=45))
                raw_uri = f"gs://{BUCKET}/{object_name}"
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
                    (document_id, TENANT, repo, source["source_uri"], source["source_type"], Jsonb(metadata), raw_uri, is_current),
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
