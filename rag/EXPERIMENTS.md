# Initial RAG experiments

These are development smoke checks on a small curated corpus. They are not a
load benchmark, an unbiased retrieval evaluation, or proof of migration quality.

## Dataset and method

- Two official Stripe Markdown pages: customer creation and API versioning.
- Two internal documents: Bridgewatch architecture and backend API.
- Four current documents, eighteen current chunks.
- Model: `gemini-embedding-001`, 768 dimensions, document/query retrieval task types.
- Chunking: Markdown heading context plus paragraph packing, approximately
  700 tokens per packed chunk; examples up to 1400 tokens can stay intact.
- Search: exact cosine distance in PostgreSQL/pgvector; return three passages.
- Query set: four fixed questions with independently specified source/content
  expectations in `verify.py`. These expectations are not ingested as sources.

Exact code/model/package/data versions and timings for the selected run are in
[`artifacts/sample/run.json`](artifacts/sample/run.json). Text logs contain the
actual input/output and checks.

## Saved container run

The selected complete run took **25.439 seconds**, excluding image build.
All six stages returned exit code 0:

| Stage | Process wall time (seconds) |
| --- | ---: |
| Schema initialization | 1.372 |
| Ingestion (18 cached vectors) | 4.862 |
| Repeated ingestion (18 cached vectors) | 5.298 |
| External retrieval example | 2.117 |
| Internal retrieval example | 2.305 |
| Full live verification | 8.390 |

The live pytest invocation separately passed **25 tests** in 4.57 seconds.
Three are Cloud SQL checks (schema plus two ingestion orders); the other 22
are local regressions. No bulk monitored-manifest embedding job was run.

## Observations

The first completed container run took about 26 seconds excluding image build.
Both ingestion stages reused all 18 vectors and generated zero document
embeddings because this tenant already had matching cached inputs. Each stage
took about five seconds including interpreter/import/startup time; the
ingestion script itself reported about 3.5 seconds. The live verification stage
took about eight seconds including process startup. Use the sample report for
the final saved run's exact measurements.

All four known retrieval cases found their expected evidence within the top
three. Source filters returned only the selected source type. Unknown tenant
and repository scopes returned no passages. Stored snapshots matched their
SHA-256 hashes and vectors matched the 768-dimensional schema.

An offline regression demonstrated a cache problem with release-specific
titles: unchanged content used a different input hash on every release. Using
stable `document_key` context now preserves its hash. Another regression
demonstrated lost code fences in oversized examples; continuations now keep
the language label, balanced fences, and every original code line. Unicode
prose splitting is tested for lossless character preservation.

## Decisions and next iteration

| Observation | Decision |
| --- | --- |
| Current corpus is small | Keep exact search; defer approximate indexing |
| Identifiers and narrative explanations both matter | Later compare lexical, vector, and hybrid retrieval |
| New release labels don't change old guidance | Keep release metadata outside stable embedding context |
| Breaking code examples loses useful evidence | Preserve code fences and reject oversized individual code lines |
| Four fixed questions are insufficient for quality claims | Add a larger held-out query set and label relevant passages |
| Parser currently assumes Markdown | Add format-specific parsers, especially operation/schema-aware OpenAPI |

For future retrieval experiments, hold the corpus/model constant, vary one
chunking or ranking method, and report evidence recall/relevance, latency, and
cost. For database stress experiments, use precomputed vectors so embedding
latency does not obscure database behavior. Neither experiment is claimed as
completed by these smoke checks.
