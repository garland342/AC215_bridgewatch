# GKE release and verification

> **Not the production deployment.** This directory is the original single-backend design (in-cluster pgvector and Ollama). Today it is used only by CI's Kubernetes gate, which deploys it to a throwaway kind cluster on pull requests that change its inputs; the GKE release path it once had (a `deploy-gke` job in `ci.yml` and `gke.yml`) has been removed, so the release steps below are kept for reference only. the live system at https://bridgewatch.dev is the GitHub App on GKE Autopilot, defined in [k8s/](../../k8s/), [infra/](../../infra/__main__.py) and deployed by [CD](../../.github/workflows/deploy.yml).

CI tests every pull request against the HTTP API through the dashboard proxy, including upload, dependency extraction, and a browser search against a disposable pgvector database. The Python matrix runs the RAG, monitor and agent unit suites with a 70% line coverage floor per package. The dashboard runs Node unit and Playwright tests. The Kubernetes job deploys the service images to a disposable kind cluster and retains replica logs.

For a teammate hosting the demo in a new billing project, follow the [project handoff](HANDOFF.md).

## First release

Use a billing-enabled GCP project with GKE, Artifact Registry and Vertex AI enabled. Prepare a GKE cluster with Workload Identity Federation for GKE, a default persistent-disk StorageClass, and access to pull from a Docker-format Artifact Registry repository. The deployment uses its own pgvector volume. It does not start the shared Cloud SQL instance.

Configure the GitHub **production** environment with these Actions variables:

| Variable | Value |
| --- | --- |
| GCP_PROJECT, GCP_REGION | Project ID and supported Vertex embedding region |
| GKE_CLUSTER, GKE_LOCATION | Cluster name and its region or zone |
| GCP_REGISTRY | Full Artifact Registry Docker repository prefix, e.g. `us-east1-docker.pkg.dev/PROJECT/bridgewatch` |
| GCP_WORKLOAD_IDENTITY_PROVIDER, GCP_DEPLOYER | GitHub OIDC provider resource name and deployer service account email |
| GKE_RUNTIME_GSA | Runtime Google service account with Vertex AI User. Grant the Kubernetes identity `PROJECT.svc.id.goog[bridgewatch/bridgewatch]` Workload Identity User on it. |
| BRIDGEWATCH_AGENT_MODEL | Optional model available on Vertex in the global location |

Restrict GitHub federation to this repository's production releases. Give the deployer registry write access, cluster credentials access and Kubernetes permissions to manage the resources in this directory. The GKE node identity needs registry read access. Only the dashboard Service gets a public load balancer. The default public demo shares uploaded repositories and exposes metered model calls. Use demonstration repositories.

Merge into `main` to deploy. The backend runs the API, agent, and both monitor processes on shared persistent storage. The seed init container ingests the versioned OpenAI demo documents. The dashboard scales independently. A production run verifies the public URL and generates a scannable PNG from that exact URL. Download **gke-release-evidence** for `url.txt`, `application.png`, and `scaling.log`. A failed rollout or failed HTTP check fails the release job.

## Replica demonstration

The disposable Kubernetes cluster reached 3/3 ready dashboard replicas and then 1/1. [Captured kubectl output](scaling.log) · [Successful CI run on 95d12f4](https://github.com/garland342/AC215_bridgewatch/actions/runs/47913401502)

```bash
kubectl -n bridgewatch scale deployment/dashboard --replicas=3
kubectl -n bridgewatch rollout status deployment/dashboard
kubectl -n bridgewatch get deployment/dashboard
kubectl -n bridgewatch scale deployment/dashboard --replicas=1
kubectl -n bridgewatch rollout status deployment/dashboard
kubectl -n bridgewatch get deployment/dashboard
```

To repeat the demonstration and save logs and the QR code, install kubectl, curl, jq and qrencode, select the target cluster and run `deploy/k8s/evidence.sh` from the repository root.

## Model lifecycle

The monitor learns the median interval between releases separately for OpenAI Python and Twilio OAI. The training snapshot contains 100 public GitHub releases per project (release tag and publication timestamp from each project's releases API). Append new records to `data/polling/releases.jsonl` to extend the history. Every push and PR retrains, including changes to training data or code. Duplicate tags are deduplicated, conflicting timestamps are rejected, and distinct release times are sorted before computing hourly gaps.

Training uses each stream's first 80% of timestamps. Evaluation uses the remaining chronological gaps, including the gap crossing the cutoff. The baseline is the median across streams using only timestamps available at each stream's training cutoff. Each stream needs at least 20 training and five evaluation timestamps. Promotion requires a held-out mean absolute error at least **5% below** the baseline. The checked-in snapshot produced **135.76 hours** versus **157.06 hours** across 40 held-out intervals. These metrics describe release-interval prediction, not agent patch accuracy.

```bash
python3 pipelines/train_polling.py data/polling/releases.jsonl /tmp/poll-model.json
```

The release downloads the validated model from that same CI run, bakes it into the monitor image and deploys the image by digest. The monitor divides the fitted interval by 48 to set the polling cadence with bounds of five minutes and six hours. Unmodeled streams retain their regular checks. The independent security monitor and consumer GitHub Action keep their own schedules.

## Coverage gaps

Measured locally with the backend suites and a separate line-coverage gate in CI:

| Package | Line coverage | Entirely uncovered functions include |
| --- | ---: | --- |
| RAG | 92.0% | `local_models.encoder/cross_encoder`, `main.get_versions_connection/get_embedder`, `retrieval.connect/embed_query/_vertex_client` |
| Agent | 73.6% | `handle_event.run_agent`, `server.health/run_agent_stream/get_agent_stream/_short_args/main`, `repository._utf8_prefix`, live inspection, retrieval, volume and model smoke runners and their CLI entry points |
| Monitor | 93.6% | `security.cli.run_gate`, GitHub client's context manager and close methods, `security.inventory.Dependency.to_dict` |

Coverage artifacts include per-module missing lines and per-function counts in `coverage.json`. API tests use fake model responses for deterministic validation. GKE release verification uses the deployed API and embedding model. The 70% gate measures service packages rather than deployment scripts or notebooks.
