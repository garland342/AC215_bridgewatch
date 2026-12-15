# Measured retrieval results

> **Milestone 4 snapshot (November 2026).** Retrieval benchmark evidence from that milestone; the test counts and settings below are from then, not current production. Current coverage is in [docs/TESTING.md](../../TESTING.md#coverage) and agent results in [agent/evaluation](../../../agent/evaluation/README.md#results).

The largest completed tier contained 129 documented packages, 135 documents and 2,015 chunks. The seven other tiers used the same input order. The local benchmark exercised production hybrid SQL, BGE embeddings and the optional MS MARCO MiniLM cross-encoder. The four-document Gemini result of 18/22 Hit@1 belongs to an earlier dataset and model. A fresh Vertex request during this audit returned `BILLING_DISABLED`.

| Indexed packages | Chunks | Answerable held-out questions | Hybrid Hit@1 | Reranked Hit@1 | Hybrid complete@5 | Reranked complete@5 |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 14 | 2 | 1/2 | 1/2 | 2/2 | 2/2 |
| 4 | 146 | 4 | 2/4 | 3/4 | 3/4 | 4/4 |
| 8 | 383 | 8 | 4/8 | 5/8 | 5/8 | 8/8 |
| 12 | 456 | 13 | 8/13 | 10/13 | 9/13 | 13/13 |
| 32 | 530 | 13 | 8/13 | 10/13 | 9/13 | 13/13 |
| 64 | 1,130 | 13 | 8/13 | 9/13 | 9/13 | 12/13 |
| 100 | 1,613 | 13 | 8/13 | 8/13 | 9/13 | 12/13 |
| 129 | 2,015 | 13 | 8/13 | 8/13 | 9/13 | 12/13 |

**Capacity.** All 13 labeled questions had complete top-five evidence with reranking at the 12- and 32-package checkpoints. That count fell to 12 at the 64-package checkpoint as more real dependency documentation entered the pool. A Zod validation question missed its labeled passage in the largest reranked run. These counts bound the observation to the tested corpus, label anchors and sampled checkpoints. They do not establish a general dependency ceiling. The smaller tiers also have fewer eligible questions.

**Abstention.** At the largest tier the BGE development sweep selected 0.70 cosine similarity. Ungated hybrid retrieval returned passages for all three held-out negative questions. Gated hybrid returned none for all three, but complete evidence fell from 9/13 to 8/13. Every positive still returned *something*. This distinction matters when auditing a claim that the agent had sufficient evidence. Cosine filtering and cross-encoder reranking were measured separately. The local demo enables reranking. The cloud serving default keeps the threshold unset.

**Multiple passages, versions and figures.** The reranked Requests/HTTPX question found its two required sources at ranks 2 and 1. The Pydantic v1 question found archived evidence at rank 3. The Matplotlib alternative-text question hit at rank 1. The underlying pixel colors were an out-of-corpus case. The three negatives and single multi-source question make this a diagnostic suite; they cannot establish general precision or faithfulness.

**Timing.** At 129 packages, mean held-out retrieval took roughly 25 ms for hybrid and 471 ms for reranking, on this machine. The benchmark embeds each unique question before timing retrieval. These timings omit network calls and query embedding latency. The full workload stores per-repository SQL p95s.

**Repository coverage.** At the largest tier, Prettier's real manifest declared 120 packages, of which 119 had package-scoped passages. The benchmark deliberately drew its added READMEs from Prettier; this is a favorable coverage case. The same corpus covered 1/47 Express dependencies and 8/66 Vite dependencies. A README match does not show that an upgrade is safe. The standalone dependency parser and search could process all 120 queries. The existing agent request limit is 100.

The [summary](stress-summary.json) includes per-tier metrics, actual model/input fingerprints and all workload counts. The [complete compressed run](stress-run.json.gz) includes query-level ranks, citations, development sweeps and timings. The [native refresh record](native-refresh.json) captures two actual consecutive upstream refreshes for the sample and project. The [browser screenshot](dashboard-search.png) was generated against real release-note snapshots. [Reproduction commands and methodology](../../../data/rag-stress/README.md)

## Validation scope

The regular backend suites, scratch pgvector SQL suite, frontend lint and build, 16 mocked desktop/mobile browser cases and a real desktop browser → FastAPI → BGE/pgvector search were exercised locally. The compose definition validated. The local Docker daemon returned EOF on its version check, so the live browser test used local service processes. Running the container and hosted Actions jobs on the final submission branch remains a team verification step.

| Executed check | Local result |
| --- | --- |
| RAG offline suite | 169 passed, 13 marked live skipped, 88.99% source coverage |
| Local pgvector integration subset | 5 passed, including both vector and hybrid version/threshold paths |
| Agent | 52 passed, 62.66% source coverage |
| Monitor | 316 passed, 91.34% source coverage |
| Dashboard | Lint and production build passed, 16 mocked browser tests passed, 1 additional live desktop test passed |
