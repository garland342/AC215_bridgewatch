# Host the BridgeWatch demo in your GCP project

> **Not the production deployment.** This handoff targets the original `deploy/k8s` design and a CI `deploy-gke` job that has since been removed, so these steps no longer deploy anything; kept for reference. the live system at https://bridgewatch.dev is the GitHub App on GKE Autopilot, defined in [k8s/](../../k8s/), [infra/](../../infra/__main__.py) and deployed by [CD](../../.github/workflows/deploy.yml); to recreate that in another project, run the Pulumi program in `infra/` and apply `k8s/`.

You can run the demo with your Google account and billing project. You need admin access to the GitHub repository's Actions environments (or a teammate who can set the variables for you), and permission to enable services, manage IAM and create GKE resources in your project. The app rebuilds its index from the repository's seed documents. Existing uploaded repositories, Cloud SQL records and historical experiment artifacts are outside this redeployment.

1. In Google Cloud Console, create a dedicated demo project and link it to **your active billing account**. Open Cloud Shell as yourself. These commands create billable resources. Choose a region where your project has GKE quota and Vertex AI access. [GKE setup](https://docs.cloud.google.com/kubernetes-engine/docs/how-to/creating-an-autopilot-cluster)
2. Set your project ID, then run the following in one Cloud Shell session. Use fresh names in a new project.

```bash
set -euo pipefail
export PROJECT_ID='YOUR_PROJECT_ID'
export REGION=us-east1
gcloud config set project "$PROJECT_ID"
gcloud services enable compute.googleapis.com container.googleapis.com artifactregistry.googleapis.com \
  aiplatform.googleapis.com iam.googleapis.com iamcredentials.googleapis.com sts.googleapis.com
NUMBER=$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')
for name in bw-deploy bw-runtime bw-nodes; do
  gcloud iam service-accounts create "$name"
done
account() { echo "$1@$PROJECT_ID.iam.gserviceaccount.com"; }
grant() {
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:$(account "$1")" --role="$2"
}
grant bw-nodes roles/container.defaultNodeServiceAccount
grant bw-runtime roles/aiplatform.user
grant bw-deploy roles/container.clusterViewer
gcloud artifacts repositories create bridgewatch --repository-format=docker --location="$REGION"
for entry in 'bw-nodes reader' 'bw-deploy writer'; do
  read -r sa role <<< "$entry"
  gcloud artifacts repositories add-iam-policy-binding bridgewatch --location="$REGION" \
    --member="serviceAccount:$(account "$sa")" --role="roles/artifactregistry.$role"
done
gcloud container clusters create-auto bridgewatch --location="$REGION" --service-account="$(account bw-nodes)"
gcloud container clusters get-credentials bridgewatch --location="$REGION"
kubectl create namespace bridgewatch
kubectl -n bridgewatch create rolebinding release --clusterrole=admin --user="$(account bw-deploy)"
gcloud iam service-accounts add-iam-policy-binding "$(account bw-runtime)" \
  --role=roles/iam.workloadIdentityUser --member="serviceAccount:$PROJECT_ID.svc.id.goog[bridgewatch/bridgewatch]"
```

3. Connect GitHub to GCP using short-lived credentials. Get the numeric repository ID and owner ID with `gh api repos/garland342/AC215_bridgewatch --jq '[.id,.owner.id]'` while signed in to GitHub with repository access. Use your fork's IDs if deploying from a fork. Enter them below in Cloud Shell. [GitHub federation](https://docs.cloud.google.com/iam/docs/workload-identity-federation-with-deployment-pipelines)

```bash
REPO_ID='NUMERIC_REPOSITORY_ID'
OWNER_ID='NUMERIC_OWNER_ID'
gcloud iam workload-identity-pools create bridgewatch --location=global --display-name=BridgeWatch
gcloud iam workload-identity-pools providers create-oidc github --location=global \
  --workload-identity-pool=bridgewatch --display-name=GitHub \
  --issuer-uri=https://token.actions.githubusercontent.com \
  --attribute-mapping="google.subject=assertion.sub,attribute.repository_id=assertion.repository_id,attribute.owner=assertion.repository_owner_id,attribute.ref=assertion.ref" \
  --attribute-condition="assertion.repository_id=='$REPO_ID' && assertion.repository_owner_id=='$OWNER_ID' && assertion.ref=='refs/heads/main' && assertion.sub.endsWith(':environment:production')"
POOL="projects/$NUMBER/locations/global/workloadIdentityPools/bridgewatch"
gcloud iam service-accounts add-iam-policy-binding "$(account bw-deploy)" \
  --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/$POOL/attribute.repository_id/$REPO_ID"
cat <<VALUES
GCP_PROJECT=$PROJECT_ID
GCP_REGION=$REGION
GKE_CLUSTER=bridgewatch
GKE_LOCATION=$REGION
GCP_REGISTRY=$REGION-docker.pkg.dev/$PROJECT_ID/bridgewatch
GCP_WORKLOAD_IDENTITY_PROVIDER=$POOL/providers/github
GCP_DEPLOYER=$(account bw-deploy)
GKE_RUNTIME_GSA=$(account bw-runtime)
VALUES
```

4. In **GitHub → Settings → Environments → production**, add the printed values as environment variables. Set `BRIDGEWATCH_AGENT_MODEL` to a Gemini model available to your project. Merge the deployment branch into `main`, or select **Actions → CI → Run workflow → main** after it has merged. Wait for **Publish to GKE** to finish. Download **gke-release-evidence**. Open the URL in `url.txt`, scan `application.png` on your phone, and keep `scaling.log` for the demo. Use demo code when testing uploads, because the deployment exposes a shared public workspace.

5. GKE continues serving when everyone closes their laptop. Your project pays for cluster workloads, disks, load balancing, image storage and Vertex usage. When the demo is over, the project owner can shut down the dedicated project in **IAM & Admin → Settings** after saving any data or evidence they need. Shutting down a project affects every resource in it.
