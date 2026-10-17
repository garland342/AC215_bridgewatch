# Documentation retrieval smoke checks

Verified against the live Cloud SQL database, Vertex AI, and Cloud Storage.
This file is intentionally excluded from `sources.json`.

## Corpus and storage

- Four current documents: two Stripe pages and two internal documents.
- Eighteen current chunks, each with a finite, nonzero 768-dimensional vector.
- Original Markdown snapshots exist in Cloud Storage and match recorded SHA-256 hashes.
- One earlier architecture snapshot is retained with `is_current = false`.
- No duplicate current sources and no idle application transactions were observed.
- PostgreSQL full-text matching returns repository-related passages.

## Retrieval

| Question | Required evidence | Result |
| --- | --- | --- |
| Where does Bridgewatch store uploaded repositories? | Internal architecture; `/data/repos` | Pass |
| What does POST /repos return? | Internal backend docs; `repo_id` | Pass |
| What parameters can I provide when creating a Stripe customer? | Stripe creation docs; `email` | Pass |
| How does Stripe API versioning work? | Stripe versioning page | Pass |

Internal/external source filtering passed. Unknown tenant and repository scopes
returned no passages. Long-section chunking preserved a fenced code example.

## Observed timings

- Initial ingestion: 17 new embeddings in 7.8 seconds.
- Unchanged ingestion: 17 reused embeddings in 3.9 seconds.
- Adding the retrieval architecture section: 1 new embedding and 17 reused;
  ingestion completed in 4.7 seconds.
- Full verification after that update: 7.6 seconds.
- Embeddings with a reused client generally took 0.15–0.27 seconds each.

These are development observations, not load-test results or latency guarantees.
See `rag/README.md` for commands and the process-local IPv4 workaround.
