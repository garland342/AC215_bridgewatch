# Milestone 3 evidence

Successful executions were recorded on November 9, 2026 (Eastern time); raw
records use UTC. For current commands, use the [runbook](../../RUNBOOK.md).

## Recorded system checks (November 9)

| Check | Result | Record |
| --- | --- | --- |
| Managed restore → ingest → evaluate | All three stages succeeded | [Pipeline status](records/pipeline-status.json) |
| Authenticated Cloud Run inference | HTTP 200 with three cited passages | [Response](records/deployed-response.json) |
| API validation, authentication, filtering, concurrency | 17/17 checks passed | [API checks](records/api-integration.json) |
| Production logging | Request ID matches the response | [Cloud Logging record](records/production-request-log.json) |
| Local automated checks | 361 passed, plus dashboard build/lint | [Validation summary](records/validation-summary.json) |
| Cloud-enabled Python suite | 114 passed; 3 local-only tests skipped | [JUnit results](records/live-tests.xml) |
| DVC restoration | Clean checkout and empty cache restored the corpus and full selected run | [Experiment bundle](records/experiments-bundle.json) |

These counts describe the preserved November 9 checkout, not the latest merged
workspace. Re-run the [current test commands](../../RUNBOOK.md#test-and-review-evidence)
before submission. The local and cloud-enabled suites overlap. Three explicitly opted-in role
mutation tests passed on the isolated local PostgreSQL instance. This evidence
covers retrieval, not automatic upgrade repair or answer generation.

## Screenshots

| Screenshot | Contents |
| --- | --- |
| [01 — Evaluation](screenshots/01-tracked-evaluation.png) | Readable run summary, scoring scope, and five query-level examples |
| [02 — DVCLive](screenshots/02-dvclive-tracking.png) | Preserved tracker configuration, run/code/corpus identities, and logged metrics |
| [03 — DVC comparison](screenshots/03-dvc-experiment-comparison.png) | Rendered saved experiment records |
| [04 — Deployed response](screenshots/04-deployed-response.png) | Recorded authenticated request, citations, and deployment identity |
| [05 — Managed workflow](screenshots/05-managed-workflow.png) | Actual Vertex task states and paired metrics |

All five screenshots were refreshed on November 12 using isolated headless
Chrome and visually inspected for legibility and clipping. The underlying
execution records remain the original November 9 data. The selected tracked
run is evaluation, not model weight training; confirm acceptance of this
training equivalent with the TF.
Receipt views are labeled as renderings of recorded data, not terminal/cloud
console screenshots. Original HTML is in `reports/`; raw data is in `records/`.
The original DVCLive HTML uses jsDelivr libraries; the readable summary pages
and PNGs are viewable offline. Summaries do not replace the original reports.

### Required evidence: tracked run

![Tracked DVC/DVCLive evaluation showing run identity, configuration, metrics, and limitations](screenshots/02-dvclive-tracking.png)

This is the successful `m3-hybrid-final` run. Hit@5 is 100% over 22 scored
questions; four out-of-corpus diagnostics still return results. The tracker
logs one aggregate step per completed evaluation, not a training loss curve.
Compare the [readable tracker view](reports/tracking-summary.html),
[original DVCLive report](reports/dvclive-report.html),
[tracked parameters](records/dvclive-params.yaml), and
[raw metrics](records/evaluation-metrics.json).

### Required evidence: deployed response

![Authenticated Cloud Run request returning HTTP 200 and three citations with a matching production request ID](screenshots/04-deployed-response.png)

The request example, response excerpts, and request-to-log correlation all
come from the preserved successful request. Read the
[full response](records/deployed-response.json) and
[matching production log](records/production-request-log.json). The shown
`curl` command reproduces the request; the screenshot is not a terminal
capture or evidence of a new November 12 request. Authentication and invoker
access are required for a fresh check.

### Recreate the screenshots

```bash
python3 docs/evidence/milestone3/tools/render_evidence.py
```

Requires Google Chrome on macOS, or `CHROME_BIN` pointing to a Chrome binary.
The script renders local records without cloud calls, checks run/response
consistency, and updates screenshot hashes. After rendering, visually review
all five PNGs before marking the presentation refresh as inspected in the
provenance index. The raw execution records are never rewritten.

## Evaluation results

The frozen benchmark contains four documents / 20 chunks, 10 development
questions, and 22 scored test questions plus four out-of-corpus diagnostics.
Both modes retrieved expected evidence in the top five for all scored test
questions. Out-of-corpus requests still returned passages; the API has no
abstention threshold. These are small-corpus results, not a load benchmark.

| Split | Mode | Hit@1 | Hit@5 | MRR@5 |
| --- | --- | ---: | ---: | ---: |
| Development | Vector | 70.00% | 100% | 0.8500 |
| Development | Hybrid | 80.00% | 100% | 0.9000 |
| Managed test | Vector | 86.36% | 100% | 0.9318 |
| Managed test | Hybrid | 81.82% | 100% | 0.9091 |

The development comparison supports retaining hybrid, while the test results
show a better rank-one result for vector on this corpus. Paired runs reuse each
query vector across modes. Separate DVC experiments regenerated query vectors.
SQL timings exclude embeddings and the full HTTP request.

- [Managed report](reports/managed-report.html), [raw run](records/managed-run.json), [metrics](records/managed-metrics.json).
- [Development report](reports/development-report.html), [metrics](records/development-metrics.json).
- [Tracked evaluation](reports/evaluation-report.html), [DVCLive report](reports/dvclive-report.html), [DVC comparison](reports/tracked-experiments.html).

## Deployment and provenance

The authenticated API is `https://bridgewatch-rag-730570661910.us-east1.run.app`,
revision `bridgewatch-rag-00001-4tk`. The selected successful request returned
three cited passages; request ID `fcc5080123c94026b6dcd312ce712bad` appears in its
response and Cloud Logging. Anonymous access returned 403.

The successful managed run is
[m3-20261109-integration-2](https://console.cloud.google.com/vertex-ai/locations/us-east1/pipelines/runs/m3-20261109-integration-2?project=bridgewatch-511901).
The full bundle, including exact query/document vectors, remains at the output
URI in [pipeline status](records/pipeline-status.json); selected reports are
copied here without the larger vector artifacts.

Final DVC experiments `m3-vector-final` and `m3-hybrid-final` use implementation
commit `67da228d53827bb63484978288b7626173efe0f6`. Container builds retain their
original working-checkout parent `b32d6d2403ae316b30cc3bdaff90d0105469e674` plus
immutable image digests, uploaded source archives, and executed code hashes.
[Source verification](records/image-source-verification.json) confirms that
those archives match the managed fingerprint and committed serving modules.
Later documentation changes do not change the recorded execution identities.

[Capture provenance](capture-provenance.json) indexes artifact hashes and
screenshot dimensions. Raw receipts, vectors in GCS/DVC, and source identities
are preserved separately from this navigation document.

## Restore the experiments

Download the Git bundle from the URI in
[experiments-bundle.json](records/experiments-bundle.json) and verify its recorded
SHA-256. From a separate checkout containing implementation commit `67da228`:

```bash
git fetch /path/to/experiments-final.bundle 'refs/exps/*:refs/exps/*'
uv run --project rag --all-groups --locked dvc exp show --all-commits --no-pager
uv run --project rag --all-groups --locked dvc exp apply m3-vector-final
uv run --project rag --all-groups --locked dvc pull
```

Applying an experiment changes tracked workspace files. Git stores experiment
references and pointers; the configured GCS DVC remote stores snapshot/run bytes.

## Changes since Milestone 2

Since Milestone 2, the project added DVC/DVCLive tracking, labeled vector/hybrid
retrieval evaluation, a three-stage Vertex pipeline, authenticated Cloud Run
serving, structured production logging, and independent vulnerability monitoring.
RAG indexing and evaluation are the project's proposed training equivalent;
no model weights are trained or fine-tuned. Acceptance of that substitution
should be confirmed with the TF. See the [evidence](#recorded-system-checks-november-9)
for actual execution results and limitations, and the
[runbook](../../RUNBOOK.md) for reproduction and tests.

## Reproduce Milestone 3

### Reproduce tracked evaluation

Install `uv`, copy `.env.example` to `.env`, and configure the existing GCP/SQL
resources. Sign in with both `gcloud auth login` and
`gcloud auth application-default login`. In a separate terminal, keep the SQL
proxy running (match `PGHOST`/`PGPORT` in `.env`):

```bash
cloud-sql-proxy --address 127.0.0.1 --port 5433 \
  bridgewatch-511901:us-east1:bridgewatch-pg
```

Then, from the repository root:

```bash
uv sync --project rag --all-groups --locked
uv run --project rag --all-groups --locked dvc pull data/rag-eval/corpus.dvc
uv run --project rag --all-groups --locked python rag/scripts/run_evaluation.py --dry-run
uv run --project rag --all-groups --locked --env-file .env \
  dvc exp run -n m3-review-hybrid -S retrieval.mode=hybrid
uv run --project rag --all-groups --locked dvc exp show --no-pager
```

Use a unique experiment name on repeat runs. DVC/DVCLive is the W&B equivalent:
parameters, code/corpus hashes, retrieval metrics, per-query results, exact
vectors, and an HTML tracker report are preserved under
`rag/artifacts/evaluation/current/`. The frozen benchmark has four documents,
22 scored test questions, and four out-of-corpus diagnostics. Use the development
split for tuning; the commands above reproduce the selected test configuration.
See [evaluation setup and experiment restoration](../../RUNBOOK.md#evaluate-and-track-runs).

### Run Vertex AI and redeploy Cloud Run

Follow the [managed pipeline commands](../../RUNBOOK.md#run-the-managed-pipeline)
in order: set project/region variables, provision identities and secrets,
build and resolve the immutable evaluation/API images, package the frozen data,
then submit and inspect the Vertex run. The three stages materialize the
hash-checked dataset, ingest an isolated collection, and evaluate retrieval.
Each uses 1 CPU / 2 GiB with caching disabled. This workflow does not fine-tune
the embedding model.

The [Cloud Run commands](../../RUNBOOK.md#deploy-and-call-the-api) deploy the
selected evaluated collection with `python -m deploy.manage deploy`; rerun
with a new immutable image digest to redeploy. The service uses 1 CPU / 512 MiB,
0–2 instances, Secret Manager credentials, and a SELECT-only database identity.
Exact recorded values are in [deploy/milestone3.json](../../../deploy/milestone3.json).
These commands require access to the team's billed cloud resources; the runbook
also documents setup for another project.

### Call the deployed API

Your Google account must first be granted Cloud Run invoker access by a team
administrator, using the runbook's `deploy.manage invokers` command.

```bash
export SERVICE_URL=https://bridgewatch-rag-730570661910.us-east1.run.app
curl --fail-with-body -i -X POST "$SERVICE_URL/search" \
  -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
  -H 'Content-Type: application/json' \
  -d '{"query":"What parameters can I provide when creating a Stripe customer?","provider":"stripe","limit":3}'
```

The JSON response contains `query` and ranked `results` with passage `content`,
`source_uri`, and citation/ranking metadata. `/health` checks the process;
`/version` identifies the deployed code, model, corpus, and retrieval settings.
See the [complete endpoint and error reference](../../internal/backend-api.md).
Cloud uploads are disabled; the repository analysis dashboard runs locally.
[Monitoring instructions](../../RUNBOOK.md#monitor-production) explain how to
find structured requests and errors in Cloud Logging using `X-Request-ID`.
