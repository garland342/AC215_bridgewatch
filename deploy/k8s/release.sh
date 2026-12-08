#!/usr/bin/env bash
set -euo pipefail
: "${NAMESPACE:?}" "${IMAGE_PREFIX:?}" "${REVISION:?}" "${RELEASE_ID:?}"
k=(kubectl -n "$NAMESPACE")
dir=$(dirname "$0")
mkdir -p release-evidence
render() {
  envsubst '${IMAGE_PREFIX} ${REVISION} ${RELEASE_ID} ${CUTOFF} ${BACKEND_IP}' < "$dir/$1" | "${k[@]}" apply -f -
}
"${k[@]}" get secret database-password -o name
"${k[@]}" apply -f "$dir/storage.yaml" -f "$dir/services.yaml"
"${k[@]}" rollout status deployment/database --timeout=5m
"${k[@]}" create configmap "retrieval-$RELEASE_ID" \
  --from-literal=PGHOST=database --from-literal=PGDATABASE=bridgewatch --from-literal=PGUSER=bridgewatch \
  --from-literal=EMBEDDING_MODEL=BAAI/bge-base-en-v1.5 --from-literal=SOURCE_COMMIT="$REVISION" \
  --from-literal=SEARCH_COLLECTIONS="release-$RELEASE_ID" --from-literal=MONITOR_COLLECTION="release-$RELEASE_ID" \
  --from-literal=FASTEMBED_CACHE_PATH=/data/models --from-literal=TIKTOKEN_CACHE_DIR=/data/models/tiktoken \
  --dry-run=client -o yaml | "${k[@]}" apply -f -
render train.yaml
"${k[@]}" rollout status deployment/ollama --timeout=5m
"${k[@]}" exec deployment/ollama -- ollama pull qwen2.5:0.5b
job=train-$RELEASE_ID
for (( tick=0; tick<250; tick++ )); do
  state=$("${k[@]}" get job "$job" -o json | jq -r '[.status.conditions[]? | select(.status=="True") | .type] | join(" ")')
  [[ "$state" == *Complete* || "$state" == *Failed* ]] && break
  sleep 5
done
"${k[@]}" logs "job/$job" | tee release-evidence/training.log
[[ "$state" == *Complete* ]]
sed -n 's/^RELEASE_REPORT=//p' release-evidence/training.log | jq -se 'select(length==1) | .[0] | select(.passed==true)' > release-evidence/model.json
if [[ -n "${VALIDATED_MODEL:-}" ]]; then
  # Main must reproduce the tested corpus, serving configuration and held-out results.
  for model in "$VALIDATED_MODEL" release-evidence/model.json; do
    jq -S '{revision, model, corpus_sha256, labels_sha256, cutoff, metrics: (.metrics | del(.retrieval_seconds_mean))}' "$model" > "$model.comparable"
  done
  diff "$VALIDATED_MODEL.comparable" release-evidence/model.json.comparable
fi
CUTOFF=$(jq -er '.cutoff | numbers' release-evidence/model.json)
BACKEND_IP=$("${k[@]}" get service backend -o jsonpath='{.spec.clusterIP}')
export CUTOFF BACKEND_IP
render app.yaml
"${k[@]}" rollout status deployment/backend --timeout=6m
"${k[@]}" rollout status deployment/dashboard --timeout=3m
