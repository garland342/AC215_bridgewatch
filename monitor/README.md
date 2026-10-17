# Bridgewatch upstream monitor

Detects changes to the upstream API specifications and SDKs that Bridgewatch
tracks. Each run asks GitHub what changed since the last run and records it.

The monitor only *records* changes. It does not yet download the changed
files (`fetch`, planned) or rebuild past history (`backfill`, planned), and
it never decides whether a change matters. That happens downstream.

What is watched is listed in [`sources.json`](sources.json). Each source is
one repository; each of its *streams* is either the commits touching one
path, or the repository's GitHub releases. The `notes` fields say why each
stream was chosen.

## Setup

Run all commands from `monitor/`.

```bash
uv sync --locked
```

The monitor reads `GITHUB_TOKEN` from the repository root `.env` (copy
`../.env.example`). Use a fine-grained token with "Public repositories
(read-only)" access and no other permissions. Without a token the monitor
still runs, with a warning, limited to 60 GitHub requests per hour.

## Running

```bash
uv run --env-file ../.env bridgewatch-monitor check
uv run --env-file ../.env bridgewatch-monitor check --only stripe-openapi --only twilio-oai
uv run --env-file ../.env bridgewatch-monitor check --data-dir /tmp/monitor-trial
```

`--only` limits the run to some sources. `--data-dir` (or the
`MONITOR_DATA_DIR` environment variable) moves the data folder, for example
to try things out or to point at a mounted Docker volume.

A stream's first check records a baseline and reports no changes. Later
runs report what is new. Output, one line per stream:

```
stripe-openapi:commits:latest/openapi.spec3.json     not modified
stripe-openapi:commits:openapi/spec3.json            2 new
github-rest-api:commits:descriptions/api.github.com  baseline recorded
...
5 streams checked: 2 new events, 0 errors.
GitHub requests left this hour: 4987.
```

Exit codes, for schedulers: `0` all streams checked (a gap still counts as
success), `1` a stream failed or the rate limit stopped the run, `2`
configuration problem (invalid `sources.json`, corrupt `state.json`, unknown
`--only` id).

Each run makes one request per stream (more only if many commits landed
since the last run). With a token, an unchanged stream answers
`304 Not Modified`, which costs no rate limit and no body bytes.

## Data files

Written to `monitor/data/` (gitignored), one run at a time:

| File | Written how | Contents |
|---|---|---|
| `state.json` | Replaced atomically each run | What was last seen per stream: `etag`, `last_sha` (commits), `seen_release_ids` (releases), `last_checked_at`, `last_changed_at` |
| `events.jsonl` | Appended | One line per detected change, oldest first. Read by `fetch` and the scheduling model |
| `polls.jsonl` | Appended | One line per check, changed or not: `status`, `new_events`, `bytes` (compressed, as transferred), `duration_ms`, `ratelimit_remaining`, `baseline`, `gap`, `error` |

Event fields: `event_id` (stable hash of stream and ref, so a repeated
detection is skipped), `source_id`, `integration`, `source_kind`,
`repository`, `stream`, `path`, `ref` (commit SHA or release tag), `title`,
`occurred_at` (commit's committer date or release's publish date),
`detected_at`, `url`, `prerelease`.

`gap: true` means some changes since the previous check may be missing:
the last seen commit was not found within 300 commits (or upstream history
was rewritten), or no release on the latest page had been seen before.

Saves happen in the order events, polls, state, so an interrupted run is
harmless: the next run detects the same changes again and skips the ones
already recorded. A corrupt `state.json` stops the monitor with an error
rather than silently starting over.

## Tests

```bash
uv run pytest
```

Tests never touch the network. `tests/fixtures/github/` holds trimmed real
GitHub responses, recorded 2026-10-17, which pin the field names the client
reads.
