#!/usr/bin/env bash
set -euxo pipefail
k=(kubectl -n "${NAMESPACE:?}")
for replicas in 1 3 1; do
  "${k[@]}" scale deployment/dashboard --replicas="$replicas"
  "${k[@]}" rollout status deployment/dashboard --timeout=180s
  "${k[@]}" get deployment/dashboard
  "${k[@]}" get pods -l app=dashboard -o wide
  "${k[@]}" get deployment/dashboard -o json | jq -e --argjson n "$replicas" '.status.readyReplicas == $n'
  "${k[@]}" port-forward svc/dashboard 8080:80 >/tmp/scale-forward.log 2>&1 &
  forward=$!
  trap 'kill "$forward" 2>/dev/null || true' EXIT
  curl -fsS --retry 5 --retry-connrefused http://127.0.0.1:8080/api/health
  kill "$forward"
  wait "$forward" || true
  trap - EXIT
done
