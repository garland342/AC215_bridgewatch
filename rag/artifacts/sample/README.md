# Real RAG container execution evidence

This is a selected successful run of `compose.rag.yaml`, not generated example
output. The job ran against the existing Cloud SQL database, Cloud Storage
bucket, and Vertex AI. Timestamps in file/report fields use UTC.

- `run.json`: source/manifest fingerprints, model/package/chunker versions,
  database versions, document snapshots, stage exit codes, and timings.
- `01-init.log`: successful schema initialization.
- `02-ingest.log`: four documents/eighteen chunks, all matching cached inputs.
- `03-cached-ingest.log`: repeat ingestion, zero new embeddings/eighteen reused.
- `04-external-retrieval.log`: actual Stripe query and retrieved context.
- `05-internal-retrieval.log`: actual internal query and retrieved context.
- `06-verify.log`: actual vector/hash/chunking/retrieval/filter checks.
- `compose.log`: the build/startup, cloud proxy connections, pipeline, and shutdown.

All six stages exited 0. Total job time was 25.439 seconds excluding build.
The proxy's SIGTERM/143 at the end is Compose stopping the dependency after
the successful batch job, not a retrieval failure.

The Git revision identifies the parent checkout. The `code_sha256` separately
identifies the implemented source including uncommitted changes at execution.
This sample does not claim to be a cold embedding run or a scalability study.
