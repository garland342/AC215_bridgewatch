#!/usr/bin/env bash
# Demonstrates manual scaling on the production GKE cluster: the dashboard
# Deployment goes from 2 replicas to 5 under load, then back to 2.
#
# Why the dashboard: it is stateless (nginx serving the built React app and
# proxying /api), so extra copies are interchangeable and removing them loses
# nothing. The webhook writes the shared subscription file and is meant to run
# as one copy; the pipeline is a CronJob, not a Deployment.
#
# Every command and its output is appended, with timestamps, to
# docs/scaling/scaling-<UTC time>.log. Run it from the repository root, after:
#   gcloud auth login
#   gcloud container clusters get-credentials bridgewatch --location us-east1 --project bridgewatch-511901
#
# For screenshots, run this in a second terminal while the script works:
#   kubectl -n bridgewatch get pods -l app.kubernetes.io/name=dashboard -o wide -w
#
# The script always ends at 2 replicas, what k8s/dashboard.yaml declares, so
# the next CD deploy and this demonstration agree.
set -euo pipefail

NAMESPACE=bridgewatch
DEPLOYMENT=dashboard
SELECTOR=app.kubernetes.io/name=dashboard
BASE=2        # replicas in k8s/dashboard.yaml
PEAK=5        # replicas during the load
REQUESTS=600  # requests sent at the peak
PARALLEL=30   # requests in flight at once
URL=https://bridgewatch.dev/

mkdir -p docs/scaling
LOG="docs/scaling/scaling-$(date -u +%Y%m%dT%H%M%SZ).log"

# run: print a command, run it, and append both to the log.
run() {
  printf '\n[%s] $ %s\n' "$(date -u +%H:%M:%SZ)" "$*" | tee -a "$LOG"
  "$@" 2>&1 | tee -a "$LOG"
}
note() { printf '\n## %s\n' "$*" | tee -a "$LOG"; }

# Scale back to the declared size even if a step fails or Ctrl+C is pressed.
restore() { kubectl -n "$NAMESPACE" scale deployment "$DEPLOYMENT" --replicas="$BASE" >/dev/null 2>&1 || true; }
trap restore EXIT

note "Cluster and starting state"
run kubectl config current-context
run kubectl -n "$NAMESPACE" get deployment "$DEPLOYMENT"
run kubectl -n "$NAMESPACE" get pods -l "$SELECTOR" -o wide
run kubectl get nodes

note "Scale up: $BASE -> $PEAK replicas"
run kubectl -n "$NAMESPACE" scale deployment "$DEPLOYMENT" --replicas="$PEAK"
# Autopilot may need to add a node for the new pods, which can take a minute or two.
run kubectl -n "$NAMESPACE" rollout status deployment "$DEPLOYMENT" --timeout=10m
run kubectl -n "$NAMESPACE" get deployment "$DEPLOYMENT"
run kubectl -n "$NAMESPACE" get pods -l "$SELECTOR" -o wide
run kubectl get nodes

note "Load: $REQUESTS requests to $URL, $PARALLEL at a time (HTTP status: count)"
printf '[%s] $ seq %s | xargs -P %s curl %s  # status codes counted\n' \
  "$(date -u +%H:%M:%SZ)" "$REQUESTS" "$PARALLEL" "$URL" | tee -a "$LOG"
start=$(date +%s)
seq "$REQUESTS" | xargs -P "$PARALLEL" -I{} \
  curl -s -o /dev/null -m 20 -w '%{http_code}\n' "$URL" | sort | uniq -c | tee -a "$LOG"
printf 'took %ss\n' "$(( $(date +%s) - start ))" | tee -a "$LOG"
# CPU and memory per pod; metrics can lag a minute behind new pods.
run kubectl -n "$NAMESPACE" top pods -l "$SELECTOR" || true

note "Scale down: $PEAK -> $BASE replicas"
run kubectl -n "$NAMESPACE" scale deployment "$DEPLOYMENT" --replicas="$BASE"
run kubectl -n "$NAMESPACE" rollout status deployment "$DEPLOYMENT" --timeout=5m
# Terminating pods finish their open requests first (graceful shutdown).
for _ in $(seq 30); do
  [ "$(kubectl -n "$NAMESPACE" get pods -l "$SELECTOR" --no-headers | wc -l | tr -d ' ')" -le "$BASE" ] && break
  sleep 2
done
run kubectl -n "$NAMESPACE" get deployment "$DEPLOYMENT"
run kubectl -n "$NAMESPACE" get pods -l "$SELECTOR" -o wide

note "Kubernetes' own record of the scaling (events)"
run sh -c "kubectl -n $NAMESPACE get events --sort-by=.lastTimestamp | grep -iE 'ScalingReplicaSet|$DEPLOYMENT' | tail -30"

note "Site still up"
run curl -s -o /dev/null -w '%{http_code}\n' "$URL"

echo
echo "Log written to $LOG"
