# Milestone 2: historical RAG results

This consolidates the former `rag/MILESTONE2.md`, `rag/EXPERIMENTS.md`, and
`docs/retrieval-checks.md`. It describes the earlier implementation. For current
commands use the [runbook](../RUNBOOK.md); for newer evaluation and deployment
results use the [Milestone 3 evidence](../evidence/milestone3/README.md).

## Scope and reproduction

The early corpus contained two official Stripe pages (customer creation and
API versioning), two internal Bridgewatch documents, and 18 chunks. Vertex AI
provided pretrained 768-dimensional embeddings; the system did not train a new
foundation model. Docker Compose automated initialization, ingestion, cache
verification, two retrieval examples, and live checks against Cloud SQL/GCS.

The [selected original run](../../rag/artifacts/sample/README.md) retains logs
and `run.json` with code/data/model/package versions and fingerprints. Its UTC
timestamp is October 18, 2026; the source revision records its parent checkout
and a separate code hash identifies the implemented source at execution.

## Selected successful container run

All six stages exited 0. Total time was 25.439 seconds excluding image build.
Both ingestion passes reused 18 cached vectors and generated no new document
embeddings; this was not a cold-start ingestion benchmark.

| Stage | Wall time (seconds) |
| --- | ---: |
| Schema initialization | 1.372 |
| Ingestion | 4.862 |
| Repeated ingestion | 5.298 |
| External retrieval | 2.117 |
| Internal retrieval | 2.305 |
| Live verification | 8.390 |

Four fixed questions found expected evidence in the top three: repository
storage, upload response, customer creation parameters, and Stripe API
versioning. Source filters passed, unknown tenant/repository scopes returned
nothing, snapshot hashes matched, and vectors matched the 768-dimensional
schema. One earlier architecture snapshot remained as non-current history.
The separately recorded live pytest run passed 25 tests in 4.57 seconds.

## Other development observations

Earlier development checks recorded 17 new embeddings in 7.8 seconds, an
unchanged pass reusing 17 vectors in 3.9 seconds, and an update adding one vector
while reusing 17 in 4.7 seconds. Live verification after that update took 7.6
seconds. Reusing the embedding client typically gave 0.15–0.27 seconds per call.
These are separate observations, not measurements from the selected run above.

Regression work stabilized embedding inputs across release-title changes,
preserved fenced-code continuations, and retained Unicode text. The small
corpus motivated exact vector search; later work added hybrid ranking and a
labeled benchmark. The early four-question checks did not establish retrieval
quality at scale, answer generation, migration safety, or repair quality.

## Original milestone boundaries

At that point, API integration, generation, upgrade analysis, protected test
execution, and PR creation were future work. Wireframes illustrated a larger
product than the implemented upload/retrieval components. Logs did not replace
required screenshots or a team presentation. Those older limitations must not
be read as the current implementation status.
