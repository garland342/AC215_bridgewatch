# Bridgewatch runbook

Run commands from the repository root. This is the operational reference for
local development, RAG evaluation, managed execution, deployment, and logging.
Use the [architecture](internal/architecture.md),
[API reference](internal/backend-api.md), and
[recorded evidence](evidence/milestone3/README.md) for design, contracts, and results.

[Production](#operate-production-gke) · [Local app](#run-locally) · [Ingestion](#ingest-documentation) ·
[Evaluation](#evaluate-and-track-runs) · [Vertex](#run-the-managed-pipeline) ·
[Deployment](#deploy-and-call-the-api) · [Logs](#monitor-production) ·
[Tests](#test-and-review-evidence)

## Operate production (GKE)

The live system at https://bridgewatch.dev runs on the GKE Autopilot cluster
`bridgewatch` (project `bridgewatch-511901`, region `us-east1`, namespace
`bridgewatch`). Repositories connect by installing the BridgeWatch GitHub App;
there is nothing to install in a repository. What runs where is in the
[README](../README.md#production-deployment-gke).

```bash
gcloud container clusters get-credentials bridgewatch --location us-east1 --project bridgewatch-511901

kubectl -n bridgewatch get deployments,cronjobs,jobs,pods      # what is running
kubectl -n bridgewatch logs deploy/webhook -c webhook --since=1h   # GitHub App events, review Jobs started
kubectl -n bridgewatch logs deploy/api -c api --since=1h           # backend API requests
kubectl -n bridgewatch logs job/<review-job> -c worker             # one review (names: kubectl get jobs)
kubectl -n bridgewatch create job --from=cronjob/pipeline pipeline-manual-$(date +%s)   # run the hourly pipeline now
```

- **Deploy:** merge to `main`. After CI passes, the
  [CD workflow](../.github/workflows/deploy.yml) builds the four images (tagged
  with the commit), rolls them out with `kubectl apply -f k8s/`, and checks the
  live site. A manual run works only on `main`: Google trusts no other branch.
- **Infrastructure:** `cd infra && pulumi preview && pulumi up` (cluster,
  registry, identities, state bucket, budget alert, CD trust). Pulumi's state
  is in `gs://bridgewatch-511901-pulumi-state`, encrypted with Cloud KMS.
- **Shared state:** subscriptions, the outbox and review records are files in
  `gs://bridgewatch-511901-state`, mounted at `/data/monitor` in the pods.
- **Cloud SQL:** `bridgewatch-pg` runs continuously because production depends
  on it; check it with `./deploy/cloud-sql status`, and see
  [AGENTS.md](../AGENTS.md) before running anything against it.
- **Scaling:** [docs/scaling](scaling/README.md) and `deploy/scaling-demo.sh`.

The sections below on the managed Vertex pipeline, Cloud Run deployment and
Cloud Run logs describe the Milestone 3 deployment and are kept for
reproducing that milestone. The earlier GitHub Action is documented in
[integrations/github](../integrations/github/README.md).

## Configure

The local app requires Docker Desktop. Python development and cloud tools use
`uv`; dashboard development uses Node 22 or newer. Cloud-backed operations also
need `gcloud`, the Cloud SQL Auth Proxy, an active billed project, and access to
the team's existing Cloud SQL, Vertex AI, GCS, and database credentials.

Create `.env` from [`.env.example`](../.env.example) if it does not exist.
Keep existing values, passwords, and credential files out of Git.

```bash
gcloud auth login
gcloud auth application-default login
uv sync --project rag --all-groups --locked
```

These sign-ins serve different clients: `gcloud` and Python's Application
Default Credentials. Pods on GKE use Workload Identity (and Milestone 3's Cloud
Run and Vertex jobs used runtime identities).

## Run locally

Start the upload/inspection app without cloud dependencies:

```bash
docker compose up --build -d rag dashboard
```

Open http://localhost:8080. The page opens on Repositories (connected GitHub
repositories); the upload page is at http://localhost:8080/#/upload. To upload
from a terminal:

```bash
curl -F 'file=@myrepo.zip' http://localhost:8080/api/repos
```

For documentation search, configure the root `.env` GCP/SQL values and start
the search overlay. It mounts ADC and runs its own SQL proxy:

```bash
docker compose -f compose.yaml -f compose.search.yaml up --build -d rag dashboard
curl -X POST http://localhost:8000/search -H 'Content-Type: application/json' \
  -d '{"query":"What parameters can I provide when creating a Stripe customer?","provider":"stripe","limit":3}'
```

The API's interactive reference is http://localhost:8000/docs. Without the
search overlay or an equivalent database configuration, search returns 503.
If the API container is recreated, restart `dashboard` so nginx resolves its
new address. `docker compose down` stops the app; uploaded repositories persist
in the named `repo-data` volume.

For dashboard hot reload, start `rag`, then:

```bash
npm --prefix dashboard ci
npm --prefix dashboard run dev
```

Vite serves http://localhost:5173 and forwards `/api` to localhost:8000.

Run upstream detection with `docker compose run --rm monitor`. For manifests,
scheduling, and event handling, use the [monitor reference](../monitor/README.md)
and [agent reference](../agent/README.md#docker-integration). The agent shares
the local upload volume read-only and calls the RAG API for documentation.

## Ingest documentation

The default live corpus is listed in [`sources.json`](sources.json). The two
files under `docs/internal/` are also ingestion sources; their paths are citation
identities. The batch pipeline initializes schema, ingests twice to check cache
reuse, retrieves internal/external examples, and runs live verification:

```bash
SOURCE_COMMIT="$(git rev-parse HEAD)" docker compose -f compose.rag.yaml up --build \
  --abort-on-container-exit --exit-code-from rag-pipeline
```

Exit code 0 and `Pipeline passed` indicate success. Logs and `run.json` go to
`rag/artifacts/runs/<UTC-time>/`. Remove stopped job containers with
`docker compose -f compose.rag.yaml down`. This stops its proxy, not Cloud SQL.
The [RAG reference](../rag/README.md) explains chunking, snapshots, and scopes.

To run Python scripts directly, keep this proxy in a separate terminal, matching
`PGHOST` and `PGPORT` in `.env`:

```bash
cloud-sql-proxy --address 127.0.0.1 --port 5433 \
  bridgewatch-511901:us-east1:bridgewatch-pg
```

```bash
uv run --project rag --all-groups --locked --env-file .env python rag/scripts/init_db.py
uv run --project rag --all-groups --locked --env-file .env python rag/scripts/ingest.py --dry-run
uv run --project rag --all-groups --locked --env-file .env python rag/scripts/ingest.py
```

A dry run reads/chunks sources without database, bucket, or model writes.
Normal ingestion can make billable embedding requests. Ingest one process per
scope at a time. For monitor-generated manifests, pass both `--manifest PATH`
and `--repo-id upstream-monitor`; this keeps the default verification scope separate.

## Evaluate and track runs

RAG indexing/evaluation is this project's proposed training equivalent; it does
not train or fine-tune model weights. Confirm this rubric interpretation with
the TF. Frozen snapshots and
hashes are DVC-tracked; the reviewed labels are Git-tracked. Restore and validate:

```bash
uv run --project rag --all-groups --locked dvc pull data/rag-eval/corpus.dvc
uv run --project rag --all-groups --locked python rag/scripts/run_evaluation.py --dry-run
```

With the local SQL proxy running, execute paired evaluation or saved experiments:

```bash
uv run --project rag --all-groups --locked --env-file .env \
  python rag/scripts/run_evaluation.py --modes vector hybrid
uv run --project rag --all-groups --locked --env-file .env \
  dvc exp run -n vector-baseline -S retrieval.mode=vector
uv run --project rag --all-groups --locked --env-file .env \
  dvc exp run -n hybrid -S retrieval.mode=hybrid
uv run --project rag --all-groups --locked dvc exp show --no-pager
```

Use a new experiment name for each run. Tune on `evaluation.split=dev`; reserve
`test` for reporting. The [dataset reference](../data/rag-eval/README.md) explains
labels and intentional corpus refreshes. Frozen ingestion fails on a hash mismatch
and does not fetch the latest upstream pages.

Each run preserves metrics, per-query rankings/citations, exact query/document
vectors, provenance, HTML reports, and DVCLive outputs. The DVC stage always
executes because SQL state and measured latency are external effects. Paired
modes reuse query vectors and alternate execution order. Retrieval timings
exclude embedding time. Out-of-corpus cases are separate diagnostics, not
successful abstentions. See [recorded results](evidence/milestone3/README.md)
for the small benchmark's limits and restoring shared experiment records.

## Run the managed pipeline

*Milestone 3: the managed Vertex AI workflow. Production's hourly pipeline is
the GKE CronJob ([k8s/pipeline.yaml](../k8s/pipeline.yaml)).*

The Vertex workflow runs three independent containers: materialize the pinned
dataset, ingest into an isolated collection, then evaluate. Typed artifacts
connect the stages; no laptop filesystem or local proxy is shared with workers.
Tasks disable execution caching. Each database worker runs its own SQL proxy.
Each task requests 1 CPU and 2 GiB. Managed GCS artifacts are separate from DVC
versions; the evidence folder records the selected run and its restoration path.

Set configuration for the existing project; use your own values when provisioning
elsewhere. [`deploy/milestone3.json`](../deploy/milestone3.json) records the exact
selected deployed values.

```bash
export PROJECT=bridgewatch-511901
export REGION=us-east1
export DOCS_BUCKET=bridgewatch-511901-bridgewatch-docs
export SQL_CONNECTION=bridgewatch-511901:us-east1:bridgewatch-pg
export SERVICE_URL=https://bridgewatch-rag-730570661910.us-east1.run.app
export SOURCE_COMMIT="$(git rev-parse HEAD)"
export EVAL_IMAGE="$REGION-docker.pkg.dev/$PROJECT/bridgewatch/evaluation:m3"
export API_IMAGE="$REGION-docker.pkg.dev/$PROJECT/bridgewatch/api:m3"
```

On an existing SQL/GCS project, prepare APIs, identities, registry, credentials,
and the SELECT-only serving role. Provisioning reads administrator credentials
from `.env`; password values never belong in CLI arguments or pipeline parameters.

```bash
uv run --project rag --all-groups --locked python -m deploy.manage setup \
  --project "$PROJECT" --region "$REGION" --bucket "$DOCS_BUCKET" --skip-secret-bindings
uv run --project rag --all-groups --locked --env-file .env \
  python rag/scripts/provision_database.py
uv run --project rag --all-groups --locked python -m deploy.manage setup \
  --project "$PROJECT" --region "$REGION" --bucket "$DOCS_BUCKET"
uv run --project rag --all-groups --locked python -m deploy.manage preflight \
  --project "$PROJECT" --output artifacts/milestone3/preflight.json
```

Preflight fails on billing, API, authentication, or SQL readiness problems.
Cloud SQL recovery can lag billing restoration. `--secrets-only` prepares
credentials without claiming the SQL role is ready. Setup grants image reads
to existing Vertex service agents; rerun it if the first submission creates one.

Build using Cloud Build; a local Docker daemon is not required:

```bash
uv run --project rag --all-groups --locked python -m pipelines.manage build \
  --project "$PROJECT" --image-uri "$EVAL_IMAGE" --source-commit "$SOURCE_COMMIT"
uv run --project rag --all-groups --locked python -m deploy.manage build \
  --project "$PROJECT" --image-uri "$API_IMAGE" --source-commit "$SOURCE_COMMIT"
uv run --project rag --all-groups --locked python -m pipelines.manage pack \
  --dataset data/rag-eval --output artifacts/milestone3/dataset.tar.gz \
  --upload-uri "gs://$DOCS_BUCKET/milestone3/inputs/dataset-v1.tar.gz"
```

Packaging is deterministic. Use a new immutable object name for changed inputs
and set `DATASET_SHA256` to the printed archive checksum before submission:

```bash
export DATASET_SHA256="$(python3 -c 'import hashlib; from pathlib import Path; print(hashlib.sha256(Path("artifacts/milestone3/dataset.tar.gz").read_bytes()).hexdigest())')"
```

Resolve image tags:

```bash
export EVAL_IMAGE_DIGEST="$(gcloud artifacts docker images describe "$EVAL_IMAGE" --format='value(image_summary.fully_qualified_digest)')"
export API_IMAGE_DIGEST="$(gcloud artifacts docker images describe "$API_IMAGE" --format='value(image_summary.fully_qualified_digest)')"
export CORPUS_SHA256="$(uv run --project rag --all-groups --locked python -c 'from pathlib import Path; from bridgewatch_rag.snapshots import corpus_fingerprint; print(corpus_fingerprint(Path("data/rag-eval/corpus/manifest.json")))')"
```

Pin secrets to enabled numbered versions. The examples use version 1; inspect
`gcloud secrets versions list bridgewatch-pipeline-db-password --project "$PROJECT"`
and the API secret before using another project or rotated credentials.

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

Add `--dry-run` to compile/plan without cloud submission. Use a fresh collection
when data or ingestion changes. A successful submission is not a completed run;
inspect all tasks and collect its report. For the recorded successful run:

```bash
uv run --project rag --all-groups --locked python -m pipelines.manage status \
  --resource projects/730570661910/locations/us-east1/pipelineJobs/m3-20261109-integration-2 \
  --output artifacts/milestone3/pipeline-status.json \
  --collect artifacts/milestone3/managed-report
```

A private-only SQL instance also needs the correct `--network` route. Workers
use the pipeline service account and numbered Secret Manager reference. A custom
build identity can be selected with `--service-account EMAIL` on build commands.

## Deploy and call the API

*Milestone 3: the Cloud Run deployment of the retrieval API. Production is
deployed by CD to GKE ([Operate production](#operate-production-gke)); its API
is https://bridgewatch.dev/api/, unauthenticated through the dashboard.*

Deploy the immutable image and the collection that passed evaluation:

```bash
uv run --project rag --all-groups --locked python -m deploy.manage deploy \
  --project "$PROJECT" --region "$REGION" --image-uri "$API_IMAGE_DIGEST" \
  --source-commit "$SOURCE_COMMIT" --sql-connection-name "$SQL_CONNECTION" \
  --collection m3-serving-v1 --dataset-sha256 "$DATASET_SHA256" \
  --corpus-sha256 "$CORPUS_SHA256" --db-password-secret bridgewatch-api-db-password:1 \
  --mode hybrid --candidates 50 --rrf-k 60
```

This uses port 8000, 1 CPU / 512 MiB, minimum 0 and maximum 2 instances, a
runtime identity, and Cloud Run's SQL socket. Redeploy with the same command
and a new digest/configuration. Mutating management commands support `--dry-run`.
Uploads are disabled here until durable repository storage is configured.

Grant only approved Google accounts access; repeat `--email` as needed:

```bash
uv run --project rag --all-groups --locked python -m deploy.manage invokers \
  --project "$PROJECT" --email AUTHORIZED_GOOGLE_ACCOUNT
```

Then call the service or save a verified response:

```bash
curl -X POST "$SERVICE_URL/search" \
  -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
  -H 'Content-Type: application/json' \
  -d '{"query":"What parameters can I provide when creating a Stripe customer?","provider":"stripe","limit":3}'
uv run --project rag --all-groups --locked python -m deploy.manage smoke \
  --url "$SERVICE_URL" --provider stripe --expected-corpus-sha256 "$CORPUS_SHA256" \
  --expected-mode hybrid --output artifacts/milestone3/deployed-response.json
uv run --project rag --all-groups --locked python -m deploy.verify \
  --url "$SERVICE_URL" --corpus-sha256 "$CORPUS_SHA256"
```

`/health` checks the process; `/version` identifies the deployed configuration.
A cited `/search` response checks the database/model path. The smoke report
preserves allowlisted response headers and never saves the identity token.
The [API reference](internal/backend-api.md) lists endpoints and error formats.

## Monitor production

*Milestone 3: logs and metrics for the Cloud Run service. For the GKE cluster,
use `kubectl logs` ([Operate production](#operate-production-gke)) or Cloud
Logging with `resource.type="k8s_container"` and
`resource.labels.namespace_name="bridgewatch"`.*

Cloud Run collects request logs and container stdout/stderr. Structured request
records add route, status, elapsed time, request ID, model/ranking settings, and
code/corpus/revision metadata, excluding authorization and request bodies.

```bash
uv run --project rag --all-groups --locked python -m deploy.manage logs \
  --project "$PROJECT" --region "$REGION"
```

Logs Explorer filter:

```text
resource.type="cloud_run_revision"
resource.labels.service_name="bridgewatch-rag"
jsonPayload.event="http_request"
```

Filter `jsonPayload.request_id` using `X-Request-ID` from the response, or add
`severity>=ERROR`. Log readers need appropriate Cloud Logging permissions;
service invocation alone does not grant log access. Upstream polling logs are
a separate signal. Request metrics are also visible in Cloud Run's Metrics tab.

## Test and review evidence

```bash
uv run --project rag --all-groups --locked pytest -c rag/pyproject.toml -q rag/tests pipelines/tests deploy/tests
uv run --project monitor --locked pytest -q monitor/tests
uv run --project agent --locked pytest -q agent/tests
npm --prefix dashboard run build
npm --prefix dashboard run lint
```

Live SQL/model tests need the configured proxy and ADC and can issue billable
embedding requests:

```bash
uv run --project rag --all-groups --locked --env-file .env pytest -c rag/pyproject.toml -q rag/tests --live
```

Role-mutation tests additionally require explicit local-only opt-in and the
isolated local database; they skip against production. Default offline tests
cannot establish cloud connectivity. See [selected evidence](evidence/milestone3/README.md)
for actual results, screenshots, known limits, and experiment restoration.
Generated working outputs stay in ignored `artifacts/` and `rag/artifacts/`;
only selected review artifacts are kept in `docs/evidence/`.

[CI's Kubernetes gate and ML acceptance criteria](../deploy/k8s/README.md) (production scaling: [docs/scaling](scaling/README.md))
