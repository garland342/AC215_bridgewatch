# Managed RAG evaluation

The Vertex pipeline runs three separate CPU containers, linked by typed artifacts:

1. `materialize` downloads the SHA-256-pinned dataset tar, rejects unsafe archive
   paths/links, verifies every snapshot checksum and every query label, and saves
   a verified Dataset artifact.
2. `ingest` restores that artifact, starts its own authenticated Cloud SQL proxy,
   initializes the schema idempotently, and ingests into the supplied evaluation
   collection. It outputs a successful ingestion-state artifact.
3. `evaluate` restores the dataset, checks the ingestion-state identity, and calls
   the same evaluator used locally. Its output artifact is a tar of the real
   `run.json`, `metrics.json`, per-query results, HTML reports and vector inputs.
   Failure reports are uploaded before the task exits nonzero.

All tasks use 1 CPU / 2 GiB and disable Vertex task caching. Each worker has its
own filesystem; no dependency on the presenter's laptop or local SQL proxy is
present. A proxy inside the worker uses that worker's service-account identity.

From the repository root, install the locked tools:

```bash
uv sync --project rag --locked --group tracking --group pipeline
```

After freezing/versioning the corpus and queries (see `data/rag-eval/README.md`),
package the dataset. Packaging is deterministic for identical file contents:

```bash
uv run --no-sync --project rag python -m pipelines.manage pack \
  --dataset data/rag-eval --output /tmp/bridgewatch-dataset.tar.gz
```

Use the printed checksum in a new immutable GCS object name, then upload:

```bash
gcloud storage cp --no-clobber /tmp/bridgewatch-dataset.tar.gz \
  gs://BUCKET/milestone3/datasets/SHA256.tar.gz
```

Build the evaluation image with Cloud Build; Docker Desktop is not needed:

```bash
uv run --no-sync --project rag python -m pipelines.manage build \
  --project PROJECT --image-uri REGION-docker.pkg.dev/PROJECT/bridgewatch/evaluation:TAG \
  --source-commit FULL_COMMIT
```

Resolve that build's image digest in Artifact Registry and submit with the digest:

```bash
uv run --no-sync --project rag python -m pipelines.manage submit \
  --project PROJECT --region us-east1 \
  --image-uri REGION-docker.pkg.dev/PROJECT/bridgewatch/evaluation@sha256:IMAGE_DIGEST \
  --dataset-uri gs://BUCKET/milestone3/datasets/SHA256.tar.gz \
  --dataset-sha256 SHA256 --source-commit FULL_COMMIT \
  --pipeline-root gs://BUCKET/milestone3/vertex-artifacts \
  --service-account bridgewatch-pipeline@PROJECT.iam.gserviceaccount.com \
  --docs-bucket BUCKET --sql-connection-name PROJECT:REGION:INSTANCE \
  --db-password-secret projects/PROJECT/secrets/bridgewatch-pipeline-db-password/versions/1 \
  --db-name bridgewatch --db-user postgres --split test --modes vector,hybrid
```

Add `--dry-run` to compile the exact specification and save a submission plan
without submitting a cloud job. The submission JSON and compiled definition
default to `artifacts/milestone3/`. The returned job ID links to the Vertex DAG;
submission alone is not proof of a successful run. Inspect all three tasks and
the evaluation artifact's `run.json` before selecting the run as evidence.

`--collection` and `--run-id` can be specified; otherwise the CLI derives a new
evaluation scope from the dataset hash and run ID. Serving can select a verified
collection through `SEARCH_COLLECTIONS`. The pipeline never automatically deploys
an API revision.

For private-only Cloud SQL, pass `--network` with the proper VPC resource and
configure the required managed networking first. A proxy does not create a VPC
route. No password is stored in pipeline parameters: only the numbered Secret
Manager version reference is included.

DVC stores versioned files in its own remote. GCS pipeline artifacts are not
automatically DVC versions. To preserve a selected managed run in DVC, download
its report artifact, extract it with the safe archive helper, `dvc add`/`dvc push`
the selected result directory, and commit its pointer and small metrics/run
metadata with Git. Never infer a DVC experiment was saved merely from `dvc push`.

Validation:

```bash
uv run --no-sync --project rag pytest -q pipelines/tests deploy/tests
```
