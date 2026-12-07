#!/usr/bin/env bash
set -euo pipefail
out=${1:-release-evidence}
mkdir -p "$out"
k=(kubectl -n bridgewatch)
for replicas in 3 1; do
  {
    echo "kubectl -n bridgewatch scale deployment/dashboard --replicas=$replicas"
    "${k[@]}" scale deployment/dashboard --replicas="$replicas"
    "${k[@]}" rollout status deployment/dashboard --timeout=5m
    "${k[@]}" get deployment/dashboard
    "${k[@]}" get pods -l app=dashboard -o wide
  } | tee -a "$out/scaling.log"
done
url=${SMOKE_URL:-}
if [[ -z "$url" ]]; then
  "${k[@]}" wait service/dashboard --for=jsonpath='{.status.loadBalancer.ingress[0].ip}' --timeout=10m
  ip=$("${k[@]}" get service/dashboard -o jsonpath='{.status.loadBalancer.ingress[0].ip}')
  url="http://$ip"
fi
curl -fsS --retry 12 --retry-all-errors --retry-delay 5 "$url/" | grep -q 'id="root"'
for route in api/health agent/health; do
  curl -fsS "$url/$route" | jq -e '.status == "ok"'
done
curl -fsS -H 'Content-Type: application/json' -d '{"query":"OpenAI SDK changes","limit":1}' "$url/api/search" | jq -e '.results | length > 0'
if [[ -n "${SMOKE_URL:-}" ]]; then exit 0; fi
printf '%s\n' "$url" > "$out/url.txt"
qrencode -o "$out/application.png" "$url"
