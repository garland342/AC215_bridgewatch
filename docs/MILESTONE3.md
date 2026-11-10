# Milestone 3: tracked RAG evaluation and deployment

We used RAG evaluation as the equivalent of model training for this
project. This workflow evaluates retrieval quality using frozen inputs; it does
not claim to train the hosted embedding or Gemini models. The API serves the
same retrieval implementation evaluated here.

Selected runs, actual screenshots, deployed responses and limitations are in
[the evidence folder](evidence/milestone3/README.md). The live authenticated API
is `https://bridgewatch-rag-730570661910.us-east1.run.app`. The successful managed
run is [m3-20261109-integration-2](https://console.cloud.google.com/vertex-ai/locations/us-east1/pipelines/runs/m3-20261109-integration-2?project=bridgewatch-511901).

## Changes since Milestone 2

- Frozen documentation snapshots with SHA-256 checks, preserving citation URLs.
- DVC data storage in GCS, experiment reproduction, parameters, and metrics.
- A labeled development/test query set; vector/hybrid retrieval comparison using
  production SQL; per-query results, saved vectors, and DVCLive reports.
- A managed Vertex workflow with explicit dataset → ingestion → evaluation
  artifact dependencies and disabled execution caching.
- Authenticated Cloud Run deployment tooling, immutable image references,
  Secret Manager credentials, and a separate read-only serving database role.
- Structured request logs, trace/request IDs, and code/corpus/revision metadata.

## Prerequisites

Run commands from the repository root. Install `uv`, `gcloud`, and the Cloud SQL
Auth Proxy. Use an active billed GCP project with Vertex AI, Cloud SQL pgvector,
GCS, Cloud Build, Artifact Registry, Cloud Run, and Secret Manager enabled.
Authenticate both the CLI and Application Default Credentials:

```bash
gcloud auth login
gcloud auth application-default login
uv sync --project rag --all-groups --locked
```

The root `.env` provides the existing project, region, document bucket and
administrator `PG*` settings. Never put password values in pipeline parameters
or deploy commands. A running SQL proxy must match `PGHOST` and `PGPORT` when
running ingestion/evaluation locally. Deployed workers use their own identities
and proxy/socket connections, without depending on the presenter's laptop.

```bash
cloud-sql-proxy --address 127.0.0.1 --port 5433 \
  bridgewatch-511901:us-east1:bridgewatch-pg
```

Cloud SQL can remain suspended for some time after a billing issue is resolved.
The deployment preflight checks billing, required APIs, and the database state;
an active billing account alone is not proof the database is usable:

```bash
uv run --project rag --all-groups --locked python -m deploy.manage preflight \
  --project bridgewatch-511901 --output artifacts/milestone3/preflight.json
```

## Data and experiment tracking

`data/rag-eval/corpus.dvc` points to the frozen corpus. Its configured DVC remote
is `gs://bridgewatch-511901-bridgewatch-docs/dvc`. The small query set is reviewed
in Git. Snapshot paths are relative to `corpus/manifest.json`, while `source_uri`
keeps the original citation. Changing a snapshot without updating its recorded
hash fails validation before ingestion.

```bash
uv run --project rag --all-groups --locked dvc pull data/rag-eval/corpus.dvc
uv run --project rag --all-groups --locked python rag/scripts/run_evaluation.py --dry-run
```

To intentionally create a new corpus version, run `freeze_corpus.py --help`,
review the newly fetched bytes and labels, then `dvc add` and `dvc push` the
corpus and commit its updated pointer. Evaluation itself reads frozen files;
it does not fetch the latest upstream documentation.

The dataset contains 10 development questions, 22 scored test questions and
four test questions outside the corpus. Do not tune using the held-out test
results. Evidence labels specify a source and literal anchors that must appear
in the same returned passage. Questions outside the corpus are diagnostics:
retrieval currently has no abstention threshold, so returning passages for them
does not establish that the system can answer them.

The full local workflow initializes schema, ingests an isolated corpus
collection, then evaluates it. It may issue billable embedding requests. The
generated collection identifies the corpus, embedding model and ingestion code;
the live upstream-monitor collection is excluded.

```bash
uv run --project rag --all-groups --locked --env-file .env \
  python rag/scripts/run_evaluation.py --modes vector hybrid
```

For DVC experiment comparisons, run one configured mode per experiment:

```bash
uv run --project rag --all-groups --locked --env-file .env \
  dvc exp run -n vector-baseline -S retrieval.mode=vector
uv run --project rag --all-groups --locked --env-file .env \
  dvc exp run -n hybrid -S retrieval.mode=hybrid
uv run --project rag --all-groups --locked dvc exp show --no-pager
```

For tuning, set `evaluation.split=dev`; the final reported configuration uses
`test`. The `evaluate` stage always executes because database writes and latency
measurements are external effects. DVC cannot infer the state of Cloud SQL from
a cached output. Commit new code/configuration files before sharing experiments
so another checkout has the commands and modules it needs. Ordinary Git pushes
do not publish hidden DVC experiment references: use DVC's experiment sharing
commands, or apply/commit the selected result and push its DVC artifacts.

Each evaluation preserves:

- `run.json`: success/failure, code fingerprint, Git revision, corpus/query
  hashes, model/settings, actual document/chunk IDs and per-query outputs.
- `metrics.json`: hit@1, hit@5, truncated MRR, evidence recall@5, counts and timings.
- `report.html` and `dvclive/`: readable evaluation and tracking evidence.
- Exact query and document vectors for inspecting the indexed/retrieved inputs.

The orchestrator additionally writes `pipeline.json` and stage logs. DVC caches
the complete run bundle and keeps a separate uncached metrics file for
comparison. A dry run does not create successful execution evidence.

Both ranking modes use the same query vector and consistent database snapshot.
Their execution order alternates across queries to reduce ordering effects.
Retrieval timings exclude embedding time, which is recorded separately. This
small benchmark does not establish statistical superiority, production latency
percentiles, or migration/repair quality.

## Managed Vertex workflow

The pipeline uses three container tasks. Materialization verifies the immutable
input archive and all labels. Ingestion uses the frozen corpus in an isolated
collection. Evaluation consumes the ingestion artifact and saves a report
bundle to the pipeline artifact store. Tasks do not share local disks.

Set the deployment variables to your actual project/configuration:

```bash
export PROJECT=bridgewatch-511901
export REGION=us-east1
export DOCS_BUCKET=bridgewatch-511901-bridgewatch-docs
export SQL_CONNECTION=bridgewatch-511901:us-east1:bridgewatch-pg
export SERVICE_URL=https://bridgewatch-rag-730570661910.us-east1.run.app
export SOURCE_COMMIT="$(git rev-parse HEAD)"
export EVAL_IMAGE="$REGION-docker.pkg.dev/$PROJECT/bridgewatch/evaluation:m3"
export API_IMAGE="$REGION-docker.pkg.dev/$PROJECT/bridgewatch/rag:m3"
```

Create the database secrets and role using administrator environment settings.
The provisioning command retains passwords only in Secret Manager and the
database. If SQL is still recovering, `--secrets-only` prepares secrets without
claiming the serving role is ready.

```bash
uv run --project rag --all-groups --locked --env-file .env \
  python rag/scripts/provision_database.py
uv run --project rag --all-groups --locked python -m deploy.manage setup \
  --project "$PROJECT" --region "$REGION" --bucket "$DOCS_BUCKET"
```

Build both images using Cloud Build; a local Docker daemon is not required:

```bash
uv run --project rag --all-groups --locked python -m pipelines.manage build \
  --project "$PROJECT" --image-uri "$EVAL_IMAGE" --source-commit "$SOURCE_COMMIT"
uv run --project rag --all-groups --locked python -m deploy.manage build \
  --project "$PROJECT" --image-uri "$API_IMAGE" --source-commit "$SOURCE_COMMIT"
```

Pack and upload the reviewed dataset using a unique object name:

```bash
uv run --project rag --all-groups --locked python -m pipelines.manage pack \
  --dataset data/rag-eval --output artifacts/milestone3/dataset.tar.gz \
  --upload-uri "gs://$DOCS_BUCKET/milestone3/inputs/dataset-v1.tar.gz"
```

Use the archive SHA printed by this command as `DATASET_SHA256`. Resolve image
tags to immutable Artifact Registry `@sha256:...` references before submission
or deployment. Resolve secrets to numbered versions rather than `latest`.
Set `EVAL_IMAGE_DIGEST`, `API_IMAGE_DIGEST`, and `DATASET_SHA256` accordingly.
The exact selected deployment values are also recorded in
[`deploy/milestone3.json`](../deploy/milestone3.json).

```bash
export EVAL_IMAGE_DIGEST="$(gcloud artifacts docker images describe "$EVAL_IMAGE" --format='value(image_summary.fully_qualified_digest)')"
export API_IMAGE_DIGEST="$(gcloud artifacts docker images describe "$API_IMAGE" --format='value(image_summary.fully_qualified_digest)')"
export CORPUS_SHA256="$(uv run --project rag --all-groups --locked python -c 'from pathlib import Path; from bridgewatch_rag.snapshots import corpus_fingerprint; print(corpus_fingerprint(Path("data/rag-eval/corpus/manifest.json")))')"
```

Inspect numbered secret versions with `gcloud secrets versions list
bridgewatch-api-db-password --project "$PROJECT"` and the corresponding
pipeline secret command. The examples below use version 1; substitute the
enabled version actually provisioned for each account.

```bash
uv run --project rag --all-groups --locked python -m pipelines.manage submit \
  --project "$PROJECT" --region "$REGION" --image-uri "$EVAL_IMAGE_DIGEST" \
  --dataset-uri "gs://$DOCS_BUCKET/milestone3/inputs/dataset-v1.tar.gz" \
  --dataset-sha256 "$DATASET_SHA256" --source-commit "$SOURCE_COMMIT" \
  --pipeline-root "gs://$DOCS_BUCKET/milestone3/pipelines" \
  --service-account "bridgewatch-pipeline@$PROJECT.iam.gserviceaccount.com" \
  --docs-bucket "$DOCS_BUCKET" --sql-connection-name "$SQL_CONNECTION" \
  --db-password-secret "projects/$PROJECT/secrets/bridgewatch-pipeline-db-password/versions/1" \
  --collection m3-serving-v1 --output artifacts/milestone3/pipeline-submission.json
```

The submission record includes the managed job resource and console URL; a
successful submission is not a successful execution. Inspect all three tasks
and the output report's `success` before accepting the run. The selected serving
collection must be the one evaluated. Use a fresh collection for changed inputs
or ingestion code. For private-only SQL instances, configure the pipeline's
network option as well as its SQL credentials.

Inspect and collect a completed run without relying on a console screenshot:

```bash
uv run --project rag --all-groups --locked python -m pipelines.manage status \
  --resource projects/730570661910/locations/us-east1/pipelineJobs/m3-20261109-integration-2 \
  --output artifacts/milestone3/pipeline-status.json \
  --collect artifacts/milestone3/managed-report
```

The command only accepts a successful evaluator bundle as success evidence.
On a newly enabled project, the Vertex managed service agent also needs image
read access to the Artifact Registry repository. `deploy.manage setup` grants
that access to existing Vertex service agents; rerun setup if a service agent
is created by the first submission. The Cloud Resource Manager API is required
by the SDK's bucket-ownership verification and is included in setup/preflight.

## Cloud Run deployment and API access

Deploy the immutable API image with the selected collection. The command sets
port 8000, a dedicated runtime identity, a numbered password secret, the Cloud
SQL connection and bounded scaling. Access is authenticated. Repository uploads
are disabled for this search deployment because local instance files are not
durable shared storage. Local Compose upload/inspection continues to work.

```bash
uv run --project rag --all-groups --locked python -m deploy.manage deploy \
  --project "$PROJECT" --region "$REGION" --image-uri "$API_IMAGE_DIGEST" \
  --source-commit "$SOURCE_COMMIT" --sql-connection-name "$SQL_CONNECTION" \
  --collection m3-serving-v1 --dataset-sha256 "$DATASET_SHA256" \
  --corpus-sha256 "$CORPUS_SHA256" \
  --db-password-secret bridgewatch-api-db-password:1
```

Repeat this command with the new immutable image/configuration to redeploy.
Grant each teaching-staff Google identity `roles/run.invoker` on this service:

```bash
gcloud run services add-iam-policy-binding bridgewatch-rag \
  --project "$PROJECT" --region "$REGION" \
  --member 'user:STAFF_GOOGLE_ACCOUNT' --role roles/run.invoker
```

Then verify real inference using the service URL returned by Cloud Run:

```bash
uv run --project rag --all-groups --locked python -m deploy.manage smoke \
  --url "$SERVICE_URL" --provider stripe \
  --output artifacts/milestone3/deployed-response.json
```

The smoke command obtains a token internally and saves the actual request and
response without saving the token. `GET /health` checks only the process;
`GET /version` identifies code/corpus/model settings. The successful `/search`
request is the proof of database and model integration. See
[backend-api.md](internal/backend-api.md) for the request/response contract.

Run the deployed validation, authentication, scope and concurrency checks:

```bash
uv run --project rag --all-groups --locked python -m deploy.verify \
  --url "$SERVICE_URL" --corpus-sha256 "$CORPUS_SHA256"
```

The selected run passed all 17 checks. This is a small functional concurrency
check rather than a load benchmark.

## Production monitoring

Cloud Run captures request logs and container stdout/stderr in Cloud Logging.
The application's structured request record includes route, status, elapsed
milliseconds, request ID, result count where available, embedding model,
retrieval mode, code revision and corpus version. It excludes authorization,
request bodies, and query strings from these request records.

```bash
uv run --project rag --all-groups --locked python -m deploy.manage logs \
  --project "$PROJECT" --region "$REGION"
```

Logs Explorer filter for application request records:

```text
resource.type="cloud_run_revision"
resource.labels.service_name="bridgewatch-rag"
jsonPayload.event="http_request"
```

Add `severity>=ERROR` for failures or filter `jsonPayload.request_id` to find
the record matching the response's `X-Request-ID`. Staff viewing logs need
appropriate Cloud Logging read permissions. Upstream-monitor poll logs are a
separate signal and do not replace these inference-service logs.

## Testing and evidence

```bash
uv run --project rag --all-groups --locked pytest -c rag/pyproject.toml -q rag/tests pipelines/tests deploy/tests
uv run --project rag --all-groups --locked --env-file .env pytest -q rag/tests --live
uv run --project monitor --locked pytest -q monitor/tests
uv run --project agent --locked pytest -q agent/tests
```

Live tests need a working SQL proxy and credentials, and some call Vertex AI.
Also run the tracked workflow and remote smoke check above. Default unit tests
cannot establish cloud connectivity. Pipeline/archive tests cover artifact
dependencies, tampering/path handling and disabled caching; deployment tests
verify authentication and credential references.

Save actual selected reports, tracker/managed-run screenshots, remote inference
response and production log evidence under `docs/evidence/milestone3/`. Record
limitations honestly: local database tests, fixture vectors, failed runs and
historical evidence must not be presented as successful managed execution.
The submission README should link the selected evidence, and the final
`milestone3` branch must contain all reproduction files and DVC pointers.
