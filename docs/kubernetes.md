# Kubernetes deployment and model promotion

> **This is CI's Kubernetes gate, not the production cluster.** It describes the `deploy/k8s` design that CI deploys to a throwaway kind cluster on pull requests that change its inputs (or on a manual run). The live system at https://bridgewatch.dev runs on GKE Autopilot from [k8s/](../k8s/) and [infra/](../infra/__main__.py), deployed by [CD](../.github/workflows/deploy.yml); its scaling evidence is in [docs/scaling](scaling/README.md). The "Connecting a persistent GKE target" section below is kept for reference; the CI job it described has been removed.

BridgeWatch deploys the repository analysis flow into a private Kubernetes namespace. A dashboard Service proxies to the RAG and agent APIs. They share a single backend pod so the agent can read uploaded repositories from a read-only mount. PostgreSQL with pgvector and Ollama each use their own persistent volume. The dashboard is stateless and scales independently. The repository's upstream monitor remains a separately operated collector. The validation and deployment inputs are the reviewed snapshots and catalog revisions committed to Git.

## What CI exercises

Every pull request and push to `main` runs unit tests for RAG, agent, monitor and dashboard, including unit tests in the first-party container environments. The Kubernetes job below runs only on pull requests that change its inputs, or on a manual run. Browser tests exercise upload, extraction, retrieval and streamed analysis. The Kubernetes job creates a kind cluster, builds the candidate index, fits and checks the retrieval cutoff, deploys the services, changes the dashboard replica count and calls the exposed APIs through nginx. It publishes the training log, per-query metrics and scaling log as the **kubernetes-evidence** artifact. PostgreSQL and Ollama use upstream images and are exercised by integration tests.

Each Python service independently requires at least 70% of executable lines in its application package. Branch coverage is also measured. Each **reports-rag**, **reports-agent** and **reports-monitor** artifact includes a per-function list of uncovered lines in **coverage-gaps.txt**, plus machine-readable coverage and JUnit results. The suite excludes external scripts and notebooks from this line denominator. Some gaps are exercised by separate integration jobs whose coverage is recorded independently.

| Package | Measured line coverage in the first Kubernetes push (historical; current numbers in [TESTING.md](TESTING.md#coverage)) | Examples of functions with uncovered lines |
| --- | --- | --- |
| RAG | 831/903 (92.03%) | Database connection failures, Vertex embedding, model loading, snapshot input validation |
| Agent | 610/836 (72.97%) | Live Gemini inspection and CLI entry points, repository read error paths |
| Monitor | 2,247/2,402 (93.55%) | CLI manifest reporting, persistence error handling, envelope evidence extraction |

[Coverage artifacts for the measured revision](https://github.com/garland342/AC215_bridgewatch/actions/runs/46339790389)

## Preprocessing, training and release criteria

1. Resolve 12 dependency documents, six additional sources and the two demo release notes from their pinned catalog. Verify byte hashes before indexing. The image contains the same corpus and CPU encoder for training and serving.
2. Ingest into a release-specific pgvector collection. Preprocessing uses the application's format parser, chunker, embedding inputs, package metadata and version handling. The Job validates every positive label against actual chunk text and source identity.
3. Fit one supervised retrieval parameter, the cosine rejection cutoff, against the development questions. The objective balances complete evidence among answerable questions and correct rejection among unanswerable ones. Ties favor recall. BGE and Qwen use pretrained weights.
4. Evaluate the selected cutoff once on the held-out split for this release. Require at least 13 answerable and three unanswerable cases, Hit@1 and complete evidence@5 of at least 60%, positive result coverage of at least 90%, and zero false accepts. These floors preserve the recorded 12-package baseline. Complete evidence requires every labeled passage to be present. With the original labels, the first Kubernetes run scored 8/13 at rank one, 8/13 complete at five, 13/13 with some result and 0/3 false accepts, at a learned cutoff of 0.70. The small question set limits what those numbers establish.
5. Passing validation enables rollout of that collection and cutoff. Under the hybrid API's default gate, a package-scoped query of four or more words can also match its literal phrase in a candidate passage. An explicitly supplied similarity bound is strict. Separate API regressions exercise exact release text and an unsupported question.

Pull requests that change the catalogs, snapshots, labels or application code run this process. To add a source, commit its URI, immutable revision and hash, plus reviewed evidence labels where appropriate. A new dataset must keep previous labels valid or update them in review. Uploaded user repositories trigger analysis only. Upstream publication enters the release pipeline when its revised catalog or snapshot is committed. Quality scores apply to retrieval; agent output quality needs its own labeled evaluation.

## Scaling evidence

The captured cluster log records ready replicas of 1/1, 3/3 and 1/1 and a successful API health call after every change. [Scaling log](evidence/kubernetes/scaling.log) · [Originating job](https://github.com/garland342/AC215_bridgewatch/actions/runs/46339796501/job/141588488519)

To reproduce in a namespace with a running release, use the commands below. The CI script also checks the exact ready count and briefly port-forwards the dashboard Service for a health check at each size.

```bash
kubectl -n bridgewatch scale deployment/dashboard --replicas=3
kubectl -n bridgewatch rollout status deployment/dashboard
kubectl -n bridgewatch get deployment/dashboard
kubectl -n bridgewatch scale deployment/dashboard --replicas=1
kubectl -n bridgewatch rollout status deployment/dashboard
kubectl -n bridgewatch get deployment/dashboard
```

## Connecting a persistent GKE target

> **Kept for reference.** The CI job these settings fed (`deploy-gke`) has been removed. Production is deployed by [CD](../.github/workflows/deploy.yml) to the cluster defined in [infra/](../infra/__main__.py); see the [README](../README.md#production-deployment-gke).

A team cloud administrator supplies a GKE cluster with a reachable control plane, linux/amd64 nodes, a default storage class for ReadWriteOnce volumes, capacity for CPU inference, and an Artifact Registry Docker repository. The existing Cloud Run deployment is a separate target. With kubectl authenticated to the chosen GKE context, create the namespace and its database password once.

```bash
kubectl create namespace bridgewatch
openssl rand -hex 32 | tr -d '\n' | kubectl -n bridgewatch create secret generic database-password --from-file=password=/dev/stdin
```

Configure GitHub's **production** environment with these variables.

| Variable | Value |
| --- | --- |
| GCP_PROJECT, GKE_CLUSTER, GKE_LOCATION | Project ID, cluster name and region or zone |
| ARTIFACT_REGISTRY | Repository path such as REGION-docker.pkg.dev/PROJECT/REPOSITORY |
| WIF_PROVIDER, DEPLOY_SERVICE_ACCOUNT | Full workload identity provider resource name and deployer service account email |
| K8S_NAMESPACE | Defaults to bridgewatch |

Restrict the GitHub OIDC trust to this repository's production deployment on main. The deployer needs cluster discovery, registry push and namespace permissions for the resources in deploy/k8s, Jobs/pod logs and pod exec for Ollama. GKE nodes need registry read access. [GitHub OIDC authentication](https://github.com/google-github-actions/auth) · [GKE credentials](https://github.com/google-github-actions/get-gke-credentials)

A push to main, including a PR merge, promotes images exported by the successful Kubernetes CI job to Artifact Registry. GKE builds an isolated candidate index with those images and verifies the corpus hash, labels hash, cutoff and held-out metrics against the CI artifact before updating the backend. The backend uses a Recreate rollout for its single-writer upload volume, so expect a brief interruption on promotion. Cluster Services stay private. To access the dashboard use `kubectl -n bridgewatch port-forward svc/dashboard 8080:80` and open http://localhost:8080. Previous collections are retained for rollback. Namespace operators should budget database storage for that retention.
