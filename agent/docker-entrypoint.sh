#!/bin/sh
set -eu

credential_file="${GOOGLE_APPLICATION_CREDENTIALS:-}"
if [ -z "$credential_file" ]; then
    echo "error: GOOGLE_APPLICATION_CREDENTIALS is not configured" >&2
    echo "Mount a credential file explicitly with docker compose run -v ..." >&2
    exit 2
fi
if [ ! -r "$credential_file" ]; then
    echo "error: credential file is missing or unreadable: $credential_file" >&2
    echo "Set BRIDGEWATCH_ADC_FILE to an existing local ADC file and mount it read-only." >&2
    exit 2
fi

exec "$@"
