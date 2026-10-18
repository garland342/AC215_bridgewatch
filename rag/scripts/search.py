import argparse
import time

from common import MODEL, REPO, TENANT, connect, embed, log


def search(query, source=None, *, tenant=TENANT, repo=REPO, limit=3):
    started = time.monotonic()
    query_vector = embed(query, "RETRIEVAL_QUERY")
    log(f"Question embedded in {time.monotonic() - started:.2f}s")
    started = time.monotonic()
    with connect() as connection:
        rows = connection.execute(
            """
            SELECT d.source_uri, d.source_type, d.metadata, c.content,
                   c.embedding <=> %(vector)s AS distance
            FROM chunks c
            JOIN documents d ON d.id = c.document_id
            WHERE d.tenant_id = %(tenant)s
              AND d.repo_id = %(repo)s
              AND d.is_current
              AND c.embedding_model = %(model)s
              AND (%(source)s::text IS NULL OR d.source_type = %(source)s)
            ORDER BY c.embedding <=> %(vector)s
            LIMIT %(limit)s
            """,
            {
                "vector": query_vector, "tenant": tenant, "repo": repo,
                "model": MODEL, "source": source, "limit": limit,
            },
        ).fetchall()
    log(f"Database connection and search: {time.monotonic() - started:.2f}s")
    return rows


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("query")
    parser.add_argument("--source", choices=["external", "internal"])
    parser.add_argument("--repo-id", default=REPO, help="Repository/document scope to search")
    parser.add_argument("--limit", type=int, default=3)
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    rows = search(args.query, args.source, repo=args.repo_id, limit=args.limit)
    if not rows:
        print("No matching passages in the selected scope.")
    for rank, row in enumerate(rows, start=1):
        print(f"\n{rank}. {row['metadata']['title']}")
        print(f"Type: {row['source_type']}")
        print(f"Source: {row['source_uri']}")
        print(f"Cosine distance: {row['distance']:.4f}")
        print(row["content"])


if __name__ == "__main__":
    main()
