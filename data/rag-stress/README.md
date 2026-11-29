# Retrieval stress benchmark

The catalog contains 12 pinned upstream documentation files and 12 real repository manifests across Python and npm. The larger tiers add 117 version-pinned package READMEs drawn from the dependencies of Prettier 3.4.2. Additional evidence includes four BridgeWatch internal documents, a Matplotlib HTML page with an image and alternative text, and an archived Pydantic v1 guide alongside its v2 counterpart. Every external file is verified against a recorded SHA-256. Internal sources resolve at the recorded Git commit. The runner fetches missing public inputs once into a content-addressed cache.

The progressively larger tiers use the same chunker and search SQL as the API. Each tier measures all eligible questions and a fixed cohort that is available from tier one. From tier 12 onward the held-out question set is identical. The manually authored questions use literal evidence in real documents. The runner checks that every positive label's anchors occur together in a real indexed chunk. The out-of-corpus questions have no expected evidence. A second workload runs actual generated dependency queries from each supplied manifest and measures package coverage and SQL latency. A manifest can declare zero recognizable packages. Coverage of this second workload measures whether any package-matched documentation exists.

## Run

Use a PostgreSQL/pgvector database with the BridgeWatch schema. The benchmark reads its schema and creates connection-local temporary copies of the two tables. The database user needs TEMP permission. Use a full Git checkout containing the pinned internal revision. Model weights and any uncached documentation require network access on first use.

```bash
# For a fresh local benchmark database, set PGHOST, PGPORT, PGDATABASE and PGUSER.
psql -v ON_ERROR_STOP=1 -f rag/sql/schema.sql
uv run --project rag --locked --extra local python rag/scripts/stress_retrieval.py \
  --levels 1 4 8 12 32 64 100 129 --rerank \
  --output rag/artifacts/stress/run.json
```

The JSON contains per-query evidence ranks and citations, per-repository workload counts, model identity, input fingerprints, timings and aggregate results. A sibling partial file records completed tiers during a run. Corpus growth adds genuine, distinct documents without duplicating passages or generating artificial dependencies. Extend the catalogs and labels before requesting a higher tier.

## Interpret the measurements

- Hit@1 and Hit@5 count any labeled evidence at the respective depth. Complete evidence@5 requires **every** evidence item. Evidence recall@5 gives partial credit. MRR scores the first relevant passage among the returned results.
- No-answer false acceptance counts negative questions returning any passage. Answerable coverage counts positive questions retaining at least one passage, regardless of its correctness. These metrics have different denominators.
- The gate tries no cutoff and cosine thresholds 0.30 through 0.95 in 0.05 increments. At each tier it uses development questions only, balancing full evidence recovery against correct rejection, with ties favoring the lower threshold. At tier one a missing development class prevents calibration. Inspect the selected threshold once on the test split.
- The cross-encoder experiment reranks the first 15 hybrid candidates and keeps five, with no cosine gate. The package experiment applies a metadata filter when exactly one indexed package is named in a question. These are separate comparisons. Neither a high similarity nor a known citation verifies that a generated claim follows from a passage.
- The BGE CPU encoder and MS MARCO MiniLM cross-encoder have finite input lengths and may truncate long passages. Model results from this run belong to these configurations. Compare Vertex against its own labeled evaluation when billing is available.
