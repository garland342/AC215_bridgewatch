#!/usr/bin/env bash
# Deploy immutable image references using the current GKE context.
set -euo pipefail
: "${RAG_IMAGE:?}" "${AGENT_IMAGE:?}" "${DASHBOARD_IMAGE:?}" "${MONITOR_IMAGE:?}" "${GCP_PROJECT:?}"
k=(kubectl --namespace bridgewatch)
if ! kubectl get namespace bridgewatch >/dev/null 2>&1; then kubectl create namespace bridgewatch; fi
"${k[@]}" get serviceaccount bridgewatch >/dev/null || "${k[@]}" create serviceaccount bridgewatch
if [[ -n "${RUNTIME_GSA:-}" ]]; then
  "${k[@]}" annotate serviceaccount bridgewatch "iam.gke.io/gcp-service-account=$RUNTIME_GSA" --overwrite
fi
if [[ -z "$("${k[@]}" get secret database --ignore-not-found -o name)" ]]; then
  openssl rand -hex 32 | tr -d '\n' | "${k[@]}" create secret generic database --from-file=PGPASSWORD=/dev/stdin
fi
dns=$(kubectl -n kube-system get svc kube-dns -o jsonpath='{.spec.clusterIP}')
"${k[@]}" create configmap runtime --from-literal=PGHOST=postgres --from-literal=PGUSER=postgres \
  --from-literal=PGDATABASE=postgres --from-literal=SEARCH_COLLECTIONS=production --from-literal=MONITOR_COLLECTION=production \
  --from-literal=GCP_PROJECT="$GCP_PROJECT" --from-literal=GOOGLE_CLOUD_PROJECT="$GCP_PROJECT" \
  --from-literal=EMBEDDING_MODEL="${EMBEDDING_MODEL:-gemini-embedding-001}" --from-literal=FASTEMBED_CACHE_PATH=/data/models \
  --from-literal=GCP_REGION="${GCP_REGION:-us-east1}" --from-literal=GOOGLE_CLOUD_LOCATION=global \
  --from-literal=GOOGLE_GENAI_USE_VERTEXAI=true --from-literal=BRIDGEWATCH_AGENT_MODEL="${AGENT_MODEL:-gemini-3.5-flash}" \
  --from-literal=BRIDGEWATCH_RAG_URL=http://localhost:8000 --from-literal=AGENT_DNS="$dns" \
  --dry-run=client -o yaml | "${k[@]}" apply -f -
"${k[@]}" create configmap seed --from-file=data/demo-docs --dry-run=client -o yaml | "${k[@]}" apply -f -
"${k[@]}" create configmap schema --from-file=rag/sql/schema.sql --dry-run=client -o yaml | "${k[@]}" apply -f -
"${k[@]}" apply -f deploy/k8s/storage.yaml
"${k[@]}" rollout status deploy/postgres --timeout=10m
sed -e "s|RAG_IMAGE|$RAG_IMAGE|g" -e "s|DASHBOARD_IMAGE|$DASHBOARD_IMAGE|g" \
    -e "s|AGENT_IMAGE|$AGENT_IMAGE|g" -e "s|MONITOR_IMAGE|$MONITOR_IMAGE|g" deploy/k8s/app.yaml | "${k[@]}" apply -f -
for app in backend dashboard; do "${k[@]}" rollout status deploy/"$app" --timeout=15m; done
