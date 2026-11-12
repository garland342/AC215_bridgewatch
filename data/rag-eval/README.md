# Frozen retrieval evaluation inputs

This dataset contains four real Markdown snapshots fetched on November 9, 2026
(Eastern time): two official Stripe pages and two Bridgewatch documents. The
byte-preserving originals and their SHA-256 manifest are DVC-tracked under
`corpus/`. The original `source_uri` remains the citation identity; local
`snapshot_path` values resolve beside `corpus/manifest.json`.

`queries.jsonl` is reviewed against those frozen bytes and tracked in Git. It
contains 10 development questions, 22 scored test questions, and 4 out-of-corpus
test diagnostics. Development and test questions address different details,
but this remains a small, curated evaluation of four documents, not a broad
benchmark. The team should review the labels before final submission.

Every `expected_evidence` item requires the cited source and **all** of its
case-insensitive literal `contains` anchors in one returned chunk. Each item
represents one needed passage. The snapshot tests verify that the anchors
actually occur together under the current chunker. Exact chunk IDs are not
gold labels because chunk boundaries change between implementations.

Out-of-corpus cases have `category: out_of_corpus` and empty evidence. They
must be reported separately from retrieval averages: this search API returns
ranked passages without an abstention threshold. An empty label does not mean
it successfully rejected the query. This dataset evaluates retrieval, not
answer generation, factuality, or hallucination rates.

To restore the corpus after cloning, from the repository root:

```bash
uv run --project rag --group tracking --locked dvc pull data/rag-eval/corpus.dvc
```

The remote is the team's existing GCS bucket under `dvc/`. Git stores pointers
and queries; `dvc push` stores snapshot bytes and cached run outputs. Access
requires the team's GCS permissions and Application Default Credentials.

To intentionally refresh sources, write to a **new** directory, review the
document changes and labels, then update the tracked corpus together:

```bash
uv run --project rag --locked python rag/scripts/freeze_corpus.py \
  --output data/rag-eval/corpus-next
```

The refresh command fetches upstream documents. Evaluation ingestion reads
only the saved snapshots and fails if a hash differs or a snapshot escapes its
manifest directory. Do not refresh the test set while comparing retrieval
configurations.

Use `params.yaml` to choose the retrieval mode and evaluation split. The DVC
`evaluate` stage ingests the frozen corpus into an isolated collection and
evaluates the production retrieval implementation. It always runs because
Cloud SQL state and timing measurements cannot be restored from DVC's cache.
Results only exist after a successful actual evaluation; no example scores
are supplied with this dataset.
