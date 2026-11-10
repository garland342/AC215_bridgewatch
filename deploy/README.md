# Authenticated Cloud Run inference

`manage.py` deploys the existing RAG API with real Vertex embeddings and Cloud
SQL retrieval. The selected dataset/version and retrieval mode appear in
`GET /version`. Uploads are disabled in this cloud configuration; the local
Compose shared-volume repository workflow remains documented separately.

Commands run from the repository root. Use the locked `rag` environment with
the `tracking` and `pipeline` dependency groups installed.

Read cloud readiness without changing resources:

```bash
uv run --no-sync --project rag python -m deploy.manage preflight \
  --project bridgewatch-511901 --sql-instance bridgewatch-pg \
  --output artifacts/milestone3/cloud-preflight.json
```

A suspended SQL instance, disabled billing, missing APIs or an authentication
failure produce a failed report and nonzero exit code. Successful authentication
does not establish that billing or the database is healthy.

Create dedicated runtime accounts and Artifact Registry, and grant scoped
bucket/secret access (idempotent; `--dry-run` prints the commands):

```bash
uv run --no-sync --project rag python -m deploy.manage setup \
  --project bridgewatch-511901 --region us-east1 \
  --bucket bridgewatch-511901-bridgewatch-docs
```

The accounts are `bridgewatch-api@PROJECT.iam.gserviceaccount.com` and
`bridgewatch-pipeline@PROJECT.iam.gserviceaccount.com`. Both receive Vertex AI
User and Cloud SQL Client. The pipeline can read/write its artifact bucket;
each account can access only its corresponding database-password secret.
Secret values and the read-only `bridgewatch_search` database user are prepared
by `rag/scripts/provision_database.py`; no secret value belongs in this README,
image, pipeline specification or Git. `--skip-secret-bindings` supports initial
setup before those secrets exist. The caller needs permission to deploy and act
as these runtime identities.

Build with Cloud Build:

```bash
uv run --no-sync --project rag python -m deploy.manage build \
  --project bridgewatch-511901 \
  --image-uri us-east1-docker.pkg.dev/bridgewatch-511901/bridgewatch/api:TAG \
  --source-commit FULL_COMMIT
```

The root `.gcloudignore` limits uploaded sources and excludes environments,
credentials, local databases and caches. Use a build service account with the
required build, source-bucket, registry-write and logging permissions. A custom
build identity can be selected using `--service-account EMAIL`.

Resolve the resulting image digest, select a successful evaluation collection,
and deploy:

```bash
uv run --no-sync --project rag python -m deploy.manage deploy \
  --project bridgewatch-511901 --region us-east1 \
  --image-uri us-east1-docker.pkg.dev/bridgewatch-511901/bridgewatch/api@sha256:IMAGE_DIGEST \
  --source-commit FULL_COMMIT \
  --sql-connection-name bridgewatch-511901:us-east1:bridgewatch-pg \
  --collection VERIFIED_EVALUATION_COLLECTION --dataset-sha256 FROZEN_DATASET_ARCHIVE_HASH \
  --corpus-sha256 CANONICAL_CORPUS_HASH_FROM_EVALUATION_RUN \
  --db-user bridgewatch_search --db-password-secret bridgewatch-api-db-password:1 \
  --candidates 50 --rrf-k 60
```

This uses port 8000, 1 CPU / 512 MiB, minimum 0 and maximum 2 instances. The
database connection uses Cloud Run's `/cloudsql/INSTANCE_CONNECTION_NAME` Unix
socket and a numbered Secret Manager version. Runtime ADC uses the attached
service identity; no developer credential file is mounted. `--dry-run` prints
the exact versioned deployment command without creating a revision.

Cloud Run authentication remains required. Grant each teaching staff identity
the Cloud Run Invoker role on this service, or use the TF-approved access
arrangement. The deployment script does not grant public access. A logged-in
authorized account can save real remote inference evidence with:

```bash
uv run --no-sync --project rag python -m deploy.manage invokers \
  --project bridgewatch-511901 --email AUTHORIZED_STAFF_EMAIL
```

Use only explicitly approved Google account emails. Repeat `--email` for multiple
people. Then save inference evidence:

```bash
uv run --no-sync --project rag python -m deploy.manage smoke \
  --url https://SERVICE_URL \
  --expected-corpus-sha256 CANONICAL_CORPUS_HASH_FROM_EVALUATION_RUN \
  --expected-source-commit FULL_COMMIT --expected-mode hybrid \
  --output artifacts/milestone3/deployed-response.json
```

The script fetches an identity token without printing it, calls `/search`, and
requires a successful response containing documentation passages and citations.
It saves failures as failed evidence rather than marking the deployment tested.
Capture a screenshot of a successful response for the submission.

View production logs:

```bash
uv run --no-sync --project rag python -m deploy.manage logs \
  --project bridgewatch-511901 --service bridgewatch-rag
```

Equivalent Logs Explorer query:

```text
resource.type="cloud_run_revision"
resource.labels.service_name="bridgewatch-rag"
```

Cloud Run collects request logs and container stdout/stderr. The application
adds request outcomes, elapsed time and version metadata; database and embedding
failures are logged. Grant staff the appropriate log-viewing access if they need
to inspect these directly. Redeployment uses the same command with the new image
digest and selected collection/version, followed by the remote smoke test.

References: [Cloud SQL connections](https://cloud.google.com/sql/docs/postgres/connect-run),
[Cloud Run secrets](https://cloud.google.com/run/docs/configuring/services/secrets),
[Cloud Run logs](https://cloud.google.com/run/docs/logging).
