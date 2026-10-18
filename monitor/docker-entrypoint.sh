#!/bin/sh
# Container entry point.
#
# With no arguments (what `docker compose up` does), run the monitor's part of
# the pipeline once: record what changed upstream, then list changed documents
# for ingestion. manifest runs even if check reported a failing stream, so the
# streams that did succeed still reach ingestion; the exit code is check's
# failure if there was one, otherwise manifest's.
#
# With arguments, run that bridgewatch-monitor command instead, e.g.
# `docker compose run --rm monitor backfill`.
if [ "$#" -eq 0 ]; then
    bridgewatch-monitor check
    check_status=$?
    bridgewatch-monitor manifest
    manifest_status=$?
    if [ "$check_status" -ne 0 ]; then
        exit "$check_status"
    fi
    exit "$manifest_status"
fi
exec bridgewatch-monitor "$@"
