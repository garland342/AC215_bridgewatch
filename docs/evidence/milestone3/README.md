# Milestone 3 execution evidence

This folder contains actual local DVC evaluations, a successful managed Vertex
pipeline, and an authenticated response from the deployed Cloud Run service.
They used the team's Cloud SQL / pgvector database and Vertex AI embeddings on
November 9, 2026 (Eastern time). UTC timestamps fall on November 10.

| File | What it demonstrates |
| --- | --- |
| [01-tracked-evaluation.png](01-tracked-evaluation.png) | Browser screenshot of the unmodified successful evaluation report. |
| [02-dvclive-tracking.png](02-dvclive-tracking.png) | Browser screenshot of the actual DVCLive report's metrics and plots. |
| [03-dvc-experiment-comparison.png](03-dvc-experiment-comparison.png) | Clearly labeled local rendering of the two saved DVC experiment records. |
| [dvc-experiments.json](dvc-experiments.json) | Output of `dvc exp show --json` with experiment revisions, parameters, metrics, dependencies, and output hashes. |
| [evaluation-run.json](evaluation-run.json) | Successful hybrid run, per-query rankings/citations, timing, corpus/query/code fingerprints, and database verification. |
| [evaluation-metrics.json](evaluation-metrics.json) | Exact machine-readable hybrid metrics. |
| [local-workflow.json](local-workflow.json) | Successful schema → frozen ingestion → evaluation stages and their return codes. |
| [dvclive-report.html](dvclive-report.html), [dvclive-params.yaml](dvclive-params.yaml) | The original tracker report and logged parameters. |
| [evaluation-report.html](evaluation-report.html) | The original evaluator report, including its stated limitations. |
| [tracked-experiments.html](tracked-experiments.html) | Readable evidence receipt generated from the saved DVC JSON, rather than an imitation terminal or cloud-console screen. |
| [development-run.json](development-run.json), [development-metrics.json](development-metrics.json), [development-report.html](development-report.html) | Actual paired comparison on the separate 10-question development split; both modes reused each query vector. |
| [04-deployed-response.png](04-deployed-response.png), [deployed-request.html](deployed-request.html) | Clearly labeled receipt of the real authenticated Cloud Run request, including HTTP status, request ID, revision, corpus, and actual cited passages. |
| [deployed-response.json](deployed-response.json) | Original successful remote request/response, allowlisted response headers, and verified service version. No identity token is included. |
| [api-integration.json](api-integration.json) | All 17 deployed API checks passed, covering authentication, validation, filtering, internal/external retrieval, and four concurrent requests. |
| [production-request-log.json](production-request-log.json) | Actual Cloud Logging request record with the same request ID as the successful smoke request. |
| [05-managed-workflow.png](05-managed-workflow.png), [managed-workflow.html](managed-workflow.html) | Clearly labeled receipt showing the three managed tasks succeeded and the actual paired evaluation metrics. |
| [pipeline-status.json](pipeline-status.json), [pipeline-submission.json](pipeline-submission.json) | Actual successful Vertex job status, task timestamps, pinned image/dataset, and submitted parameters. |
| [managed-run.json](managed-run.json), [managed-metrics.json](managed-metrics.json), [managed-report.html](managed-report.html) | Successful paired evaluation executed by the managed Vertex job. |
| [managed-ingestion.json](managed-ingestion.json) | Successful ingestion handoff matched to this managed run, collection, source revision, and dataset archive. |
| [api-image-build.json](api-image-build.json), [evaluation-image-build.json](evaluation-image-build.json) | Actual cloud build receipts, image digests, and uploaded-source provenance. |
| [capture-provenance.json](capture-provenance.json) | Capture method, browser, artifact SHA-256 hashes, screenshot dimensions, and verification results. |

The test split contains **22 scored questions and four out-of-corpus
diagnostics** over four frozen documents / 20 chunks. The saved vector baseline
has Hit@1 86.36% and MRR@5 0.9318; the saved hybrid run has Hit@1 81.82% and
MRR@5 0.9091. Both have Hit@5 100%. These observations do not establish that
hybrid ranking improves quality. The two DVC experiments regenerated query
embeddings independently; a paired comparison must reuse the same vectors.
Retrieval timing excludes query embedding and the complete HTTP request.

The separate paired **development** comparison used 10 Vertex query vectors
for both modes. Hybrid achieved Hit@1 80% / MRR@5 0.90, compared with vector
70% / 0.85. Both had Hit@5 100%. This offers a development-set reason to retain
hybrid ranking while honestly reporting the lower rank-one result on this
small test set. It is a local cloud-backed evaluation, not the managed pipeline
execution.

The managed job is
[`m3-20261109-integration-2`](https://console.cloud.google.com/vertex-ai/locations/us-east1/pipelines/runs/m3-20261109-integration-2?project=bridgewatch-511901).
Its materialize, ingest, and evaluate tasks all succeeded. Its paired test run
made 26 embedding calls total and reused those query vectors across both
modes. Quality scores matched the final local runs above. Managed mean SQL
retrieval was 3.10 ms for vector and 4.04 ms for hybrid, excluding embeddings
and the full API request. These small-corpus timings are not a load benchmark.
The original managed bundle, including query/document vectors, remains in GCS;
this folder omits those larger vector artifacts.

```text
gs://bridgewatch-511901-bridgewatch-docs/milestone3/pipelines/730570661910/m3-20261109-integration-2/evaluate_7834838453274542080/report
```

The deployed service is
`https://bridgewatch-rag-730570661910.us-east1.run.app`, revision
`bridgewatch-rag-00001-4tk`. It requires authentication. At 9:03:15 PM EST on
November 9, `/search` returned HTTP 200 with three cited passages and the
expected corpus/version metadata. Request ID
`fcc5080123c94026b6dcd312ce712bad` appears in both the response header and the
actual Cloud Logging record. Anonymous access returned HTTP 403 in the
integration checks.

Run `20261110T020000.062588Z` is the hybrid artifact shown here. The DVC
experiment names are `m3-vector-final` and `m3-hybrid-final`, based on the fully
tracked implementation commit `67da228d53827bb63484978288b7626173efe0f6`.
Experiment Git
references preserve the recorded code/parameters; the ordinary `source_commit`
field identifies their parent Git revision. The run's `code_sha256` identifies
the source actually executed. The earlier preliminary experiments based on
`b32d6d2` were replaced after a clean-clone check exposed missing tracked DVC
configuration in their snapshots. Later evidence documentation does not turn
the recorded runs into executions of a subsequent submission commit.

The managed/API container builds retain their original Git parent revision
`b32d6d2403ae316b30cc3bdaff90d0105469e674`, plus their exact image digests and
uploaded-source provenance. The managed evaluation records executed code
fingerprint `5c1777fd009e927e063985340095de55b8dcce146a49af4673d1446b56c30507`.
The final local runs use the later committed implementation at `67da228`.
The later provisioning-helper fixes do not change the shared evaluation and
retrieval implementation. The receipts preserve these distinct identities.

Screenshots were captured from the actual saved HTML in an isolated headless
Chrome profile and visually checked. The in-app browser execution tool was
unavailable in this session. No screenshot was drawn to resemble terminal
output, and no metric was filled with an example value. The original DVCLive
HTML loads its chart libraries from jsDelivr; the PNGs remain viewable offline.

The versioned corpus and full run bundles are stored through DVC in the team's
GCS remote. From the repository root, use `dvc exp show` to inspect saved
experiments and the reproduction commands in the root README to run another
evaluation. This folder contains selected review artifacts; it does not copy
the full vectors/cache or credentials.

## Restoring the selected experiments

The portable Git experiment bundle and its SHA-256 are recorded in
[`experiments-bundle.json`](experiments-bundle.json). Cached outputs for both
experiments are in the configured DVC GCS remote. From a checkout containing
implementation commit `67da228`, download the bundle from that JSON's `uri`,
verify its recorded SHA-256, then run:

```bash
git fetch /path/to/experiments-final.bundle 'refs/exps/*:refs/exps/*'
uv run --project rag --all-groups --locked dvc exp show --all-commits --no-pager
uv run --project rag --all-groups --locked dvc exp apply m3-vector-final
uv run --project rag --all-groups --locked dvc pull
```

A clean checkout with an empty DVC cache successfully restored the complete
selected vector run and corpus from GCS. Applying an experiment changes its
tracked workspace files; use a separate checkout for inspection if needed.

## Validation records

[`validation-summary.json`](validation-summary.json) records 361 passing local
automated tests across RAG/pipeline/deployment, monitor and agent, plus passing
dashboard build/lint. The cloud-enabled Python run passed 114 tests; three
explicitly local role-mutation tests were skipped there and passed against the
isolated local PostgreSQL instance. These suites overlap rather than represent
independent additional cases. The deployed API passed all 17 functional checks.
JUnit output is preserved in [`tests.xml`](tests.xml) and
[`live-tests.xml`](live-tests.xml).

[`image-source-verification.json`](image-source-verification.json) records
successful verification of the generation-pinned Cloud Build source archives:
the evaluator fingerprint matches the managed run, and the serving modules
match the committed implementation. The original container Git-parent labels
were retained rather than rewritten after execution.
