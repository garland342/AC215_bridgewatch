#!/bin/sh
# Run the upstream-documentation pipeline once: check -> manifest -> notify -> ingest -> analyze.
#
#   monitor/scripts/run-pipeline.sh
#
# Meant to run hourly from launchd (see monitor/README.md, "Running hourly on
# macOS"), and safe to run by hand. The five stages:
#
#   1. bridgewatch-monitor check     record new upstream changes (events.jsonl)
#   2. bridgewatch-monitor manifest  turn new events into a manifest; writes
#                                    nothing and calls nothing when no events
#                                    are new, so running it every hour is free
#   3. bridgewatch-monitor notify    deliver new changes to the repositories in
#                                    subscribers.json: a repository_dispatch
#                                    (needs BRIDGEWATCH_DISPATCH_TOKEN) or, for
#                                    "delivery": "hosted", a message in
#                                    data/outbox/
#   4. rag/scripts/ingest.py         ingest every manifest not yet listed in
#                                    data/ingested_manifests.txt into the RAG
#                                    collection "upstream-monitor"
#   5. bridgewatch-agent-analyze     BridgeWatch's hosted analysis of each
#                                    outbox message: clone, run the agent,
#                                    report as a GitHub issue. Only after a
#                                    successful ingestion (so the change's
#                                    documents are searchable), only if .env
#                                    configures the BridgeWatch GitHub App
#                                    (BRIDGEWATCH_APP_ID), and only if the
#                                    search API at BRIDGEWATCH_RAG_URL is up
#
# Why a ledger rather than "ingest the manifest just written": a manifest is
# added to the ledger only after it was ingested successfully, so anything that
# makes ingestion fail (Docker not running, expired Google login, network)
# leaves it pending and the next run retries it. Re-ingesting is safe anyway:
# document IDs come from content and unchanged chunks reuse their embeddings.
#
# The stages are independent, like docker-entrypoint.sh: manifest runs even if
# check reported a failing stream (the streams that succeeded still move on),
# and pending manifests are ingested even if this hour's manifest step failed.
# The exit code is the first failing stage's, or 0.
#
# Ingestion reaches Cloud SQL through the Auth Proxy at PGHOST:PGPORT from the
# root .env (127.0.0.1:5433). If nothing listens there, a temporary proxy
# container is started for this run and removed afterwards; a proxy that was
# already running is reused and left alone. No proxy is started when nothing
# is pending, which is most hours.
#
# Needs: uv, Docker Desktop (only when something is pending), the root .env
# (GITHUB_TOKEN, PG*, CLOUD_SQL_CONNECTION_NAME, GCP_PROJECT, DOCS_BUCKET, ...)
# and Application Default Credentials (gcloud auth application-default login).

set -u

# launchd does not load your shell's PATH; add where uv and Docker's CLI live.
PATH="$HOME/.local/bin:$HOME/.docker/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"
export PATH

REPO_ROOT=$(cd "$(dirname "$0")/../.." && pwd)
MONITOR_DIR="$REPO_ROOT/monitor"
RAG_DIR="$REPO_ROOT/rag"
ENV_FILE="$REPO_ROOT/.env"
DATA_DIR="${MONITOR_DATA_DIR:-$MONITOR_DIR/data}"
LEDGER="$DATA_DIR/ingested_manifests.txt"
COLLECTION="upstream-monitor"
PROXY_IMAGE="gcr.io/cloud-sql-connectors/cloud-sql-proxy:2.18.2"
PROXY_CONTAINER="bw-pipeline-proxy"
ADC_FILE="${GOOGLE_ADC_FILE:-$HOME/.config/gcloud/application_default_credentials.json}"

log() {
    echo "[$(date -u +%Y-%m-%dT%H:%M:%SZ)] $*"
}

# Read one setting from .env (the last assignment wins, quotes removed).
# A variable already set in this shell takes precedence.
setting() {
    eval "current=\${$1:-}"
    if [ -n "$current" ]; then
        echo "$current"
    else
        sed -n "s/^$1=//p" "$ENV_FILE" | tail -n 1 | tr -d "\"'"
    fi
}

if [ ! -r "$ENV_FILE" ]; then
    log "error: $ENV_FILE is missing; copy .env.example and fill it in"
    exit 2
fi

log "== pipeline start"

# 1. check
log "-- check"
(cd "$MONITOR_DIR" && uv run --env-file "$ENV_FILE" bridgewatch-monitor check)
check_status=$?

# 2. manifest
log "-- manifest"
(cd "$MONITOR_DIR" && uv run --env-file "$ENV_FILE" bridgewatch-monitor manifest)
manifest_status=$?

# 3. notify subscribed repositories. Hosted deliveries need no token; a
# dispatch subscriber without BRIDGEWATCH_DISPATCH_TOKEN is reported (exit 2).
log "-- notify"
(cd "$MONITOR_DIR" && uv run --env-file "$ENV_FILE" bridgewatch-monitor notify)
notify_status=$?

# 4. ingest pending manifests, oldest first (file names are UTC timestamps).
log "-- ingest"
touch "$LEDGER"
pending=""
for path in "$DATA_DIR"/manifests/*.json; do
    [ -e "$path" ] || continue
    name=$(basename "$path")
    grep -qxF "$name" "$LEDGER" || pending="$pending $name"
done

ingest_status=0
started_proxy=0
stop_proxy() {
    if [ "$started_proxy" -eq 1 ]; then
        docker stop "$PROXY_CONTAINER" >/dev/null 2>&1
        log "stopped temporary Cloud SQL proxy"
    fi
}
# Remove a proxy this run started, however the script ends (an interrupt or
# launchd stopping the job exits through the EXIT trap too).
trap stop_proxy EXIT
trap 'exit 130' INT TERM

if [ -z "$pending" ]; then
    log "no manifests pending ingestion"
else
    log "pending:$pending"
    host=$(setting PGHOST)
    port=$(setting PGPORT)
    if nc -z "${host:-127.0.0.1}" "${port:-5433}" 2>/dev/null; then
        log "using the Cloud SQL proxy already listening on ${host:-127.0.0.1}:${port:-5433}"
    else
        connection=$(setting CLOUD_SQL_CONNECTION_NAME)
        if [ ! -r "$ADC_FILE" ]; then
            log "error: no Google credentials at $ADC_FILE; run: gcloud auth application-default login"
            ingest_status=1
        elif ! docker run -d --rm --name "$PROXY_CONTAINER" \
                -p "127.0.0.1:${port:-5433}:5432" \
                -v "$ADC_FILE:/adc.json:ro" -e GOOGLE_APPLICATION_CREDENTIALS=/adc.json \
                "$PROXY_IMAGE" --address 0.0.0.0 --port 5432 "$connection" >/dev/null; then
            log "error: could not start the Cloud SQL proxy (is Docker Desktop running?); manifests stay pending"
            ingest_status=1
        else
            started_proxy=1
            # Wait up to 30 s for the proxy to accept connections.
            tries=0
            until nc -z 127.0.0.1 "${port:-5433}" 2>/dev/null || [ "$tries" -ge 30 ]; do
                sleep 1
                tries=$((tries + 1))
            done
            log "started temporary Cloud SQL proxy on 127.0.0.1:${port:-5433}"
        fi
    fi

    if [ "$ingest_status" -eq 0 ]; then
        output=$(mktemp)
        for name in $pending; do
            log "ingesting $name into $COLLECTION"
            (cd "$RAG_DIR" && uv run --env-file "$ENV_FILE" python scripts/ingest.py \
                --manifest "$DATA_DIR/manifests/$name" --repo-id "$COLLECTION") >"$output" 2>&1
            status=$?
            cat "$output"
            if [ "$status" -eq 0 ]; then
                echo "$name" >>"$LEDGER"
                log "ingested $name"
            else
                ingest_status=$status
                log "error: ingesting $name failed (exit $status); it stays pending for the next run"
                if grep -q "invalid_grant" "$output" \
                        || docker logs "$PROXY_CONTAINER" 2>&1 | grep -q "invalid_grant"; then
                    log "hint: Google credentials expired; run: gcloud auth application-default login"
                fi
                # Later manifests would most likely fail the same way; stop here
                # so they are retried in order next time.
                break
            fi
        done
        rm -f "$output"
    fi
fi

# 5. hosted analysis of the outbox. It runs after ingestion so the agent can
# search the documents of the change it analyzes; messages wait otherwise.
log "-- analyze"
analyze_status=0
OUTBOX="$DATA_DIR/outbox"
RAG_URL=$(setting BRIDGEWATCH_RAG_URL)
RAG_URL=${RAG_URL:-http://localhost:8000}
if ! ls "$OUTBOX"/*.json >/dev/null 2>&1; then
    log "nothing in the outbox"
elif [ -z "$(setting BRIDGEWATCH_APP_ID)" ]; then
    # The worker acts as the GitHub App (one-repository tokens); see agent/README.md.
    log "skipped: BRIDGEWATCH_APP_ID is not set in .env; messages stay in the outbox"
elif [ "$ingest_status" -ne 0 ]; then
    log "skipped: ingestion failed, so new documents may be missing; messages stay in the outbox"
elif ! curl -fsS "$RAG_URL/health" >/dev/null 2>&1; then
    log "skipped: no search API at $RAG_URL (start it: docker compose -f compose.yaml -f compose.search.yaml up -d rag)"
else
    (cd "$REPO_ROOT/agent" && uv run --env-file "$ENV_FILE" bridgewatch-agent-analyze --outbox "$OUTBOX")
    analyze_status=$?
fi

log "== pipeline end (check=$check_status manifest=$manifest_status notify=$notify_status ingest=$ingest_status analyze=$analyze_status)"
for status in "$check_status" "$manifest_status" "$notify_status" "$ingest_status" "$analyze_status"; do
    if [ "$status" -ne 0 ]; then
        exit "$status"
    fi
done
exit 0
