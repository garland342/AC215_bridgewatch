# Bridgewatch upstream monitor

Detects changes to the upstream API specifications and SDKs that Bridgewatch
tracks. Each run asks GitHub what changed since the last run and records it.

An independent fixed-cadence security worker detects vulnerabilities and emits
emergency scheduler events. See [Emergency vulnerability monitoring](SECURITY.md)
for `security-check`, `security-watch`, health/events, CVE synchronization, and
the upgrade waiting/validation gate. Ordinary release commands below retain
their original behavior.

Three release-monitoring commands: `check` records what changed since the last run,
`backfill` records each stream's past changes from GitHub's history, and
`manifest` turns recorded changes into a list of document versions for the
RAG ingestion pipeline (`rag/scripts/ingest.py --manifest`). The monitor
never downloads document content (ingestion does) and never decides whether
a change matters. That happens downstream.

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

## Backfilling history

```bash
uv run --env-file ../.env bridgewatch-monitor backfill                      # all available history
uv run --env-file ../.env bridgewatch-monitor backfill --since 2025-01-01   # only from this date (UTC)
uv run --env-file ../.env bridgewatch-monitor backfill --only twilio-oai
```

Reads each stream's history from GitHub (100 items per request; all five
streams' full history is about 30 requests) and appends every change not yet
in `events.jsonl`, with `origin: "backfill"`. A change has the same
`event_id` whichever command records it, so backfill and `check` never
duplicate each other, and backfill is safe to rerun, e.g. to fill a gap
`check` reported. It does not change `state.json` or write to
`polls.jsonl`.

Avoid starting it at the top of the hour, when the scheduled `check` runs:
if both record the same brand-new change at once, it can be appended twice.

## Manifests for ingestion

```bash
uv run --env-file ../.env bridgewatch-monitor manifest
```

Each stream's `documents` rules in `sources.json` say which files it
contributes (`folder`, `files` with optional wildcards like `*.json`, and
`format`: `markdown` or `openapi_json`). Streams without rules, like Stripe's
legacy v1 spec, are watched for timing only.

The first run lists the current version of every document. Later runs list
only documents whose content changed since: `manifest` lists each folder at
the new commit (release tags are resolved to their commit) and compares
git's blob hash of each file with the version handed over last, without
downloading anything. Output goes to `data/manifests/<time>.json`, a JSON
list in the format `ingest.py` reads, with these extra fields: `integration`,
`source_kind`, `repository`, `path`, `commit_sha`, `committed_at`,
`change_event_id`, `document_key` (`repository:path`, the same for every
version of a file), `blob_sha`, `format` and `packages`. `source_uri` is
pinned to the commit, so it always returns exactly that version.

`packages` comes from the source's optional `packages` list in
`sources.json`, e.g. `[{"ecosystem": "pypi", "name": "openai"}]` on
`openai-python`: the published packages whose versions are the source's
release tags (`sdk_version`). The dashboard's dependency step takes each
package's latest version from these ingested documents, so declare a package
here to cover it. Only sources with a releases stream may declare packages;
leave it out when releases are not package versions (Twilio's spec releases).
Documents ingested before a package was declared can be tagged in place with
`rag/scripts/tag_packages.py`.

A folder or file missing at an older version is skipped (it didn't exist
yet); missing at a stream's newest version it is an error, since the rule
must be wrong.

To ingest a manifest (from `rag/`; see `rag/README.md`):

```bash
uv run --env-file ../.env python scripts/ingest.py \
  --manifest ../monitor/data/manifests/<file>.json --repo-id upstream-monitor
```

## Envelopes for the agent

`envelope` prints what the agent receives for one change: the event from
`events.jsonl` plus the document versions the manifests recorded for it, in
the format defined in [`../contracts/`](../contracts/README.md)
(`change_event.v1.schema.json`). It reads local files only.

```bash
uv run bridgewatch-monitor envelope f39c4c3b          # full id or a unique prefix of 8+ characters
uv run bridgewatch-monitor envelope f39c4c3b | bridgewatch-agent-handle-event -
```

Backfilled events are refused (exit 1): history never starts agent work. The
tests check that the event dataclass and the schema match, so changing
`ChangeEvent` means changing the contract too.

## Notifying subscribed repositories

`notify` delivers new changes to the repositories listed in
`subscribers.json` in the data folder (`data/subscribers.json`, gitignored:
subscriptions are runtime data, like the ledger and the outbox;
[`subscribers.example.json`](subscribers.example.json) shows the format and can
be copied there to start). For each live event a repository
subscribed to, it sends that repository a GitHub
[`repository_dispatch`](https://docs.github.com/en/rest/repos/repos#create-a-repository-dispatch-event)
with event type `bridgewatch-upstream-change` and the event's envelope as
`client_payload`. A workflow listening for that event starts on the
repository's latest commit; BridgeWatch's own
[`bridgewatch.yml`](../.github/workflows/bridgewatch.yml) is subscribed and
writes each received change to its job summary.

```bash
uv run bridgewatch-monitor notify --dry-run   # what would be sent; sends and records nothing
uv run --env-file ../.env bridgewatch-monitor notify
```

Subscribe a repository with `subscribe` rather than editing the file: it
reads the repository's dependency files on GitHub (`requirements*.txt`,
`pyproject.toml`, `package.json`), matches the packages to integrations
through `sources.json`'s `packages`, and adds or updates its entry, subscribed
from now on. A private repository needs `BRIDGEWATCH_REPO_TOKEN` (otherwise
`GITHUB_TOKEN` is used). Re-run it after dependencies change; `since` is kept.

```bash
uv run --env-file ../.env bridgewatch-monitor subscribe owner/repo --dry-run   # what it would subscribe to
uv run --env-file ../.env bridgewatch-monitor subscribe owner/repo             # hosted delivery (default), from now
uv run --env-file ../.env bridgewatch-monitor subscribe owner/repo --since 2026-11-26   # testing: also deliver recent changes
```

This is what a GitHub App would do on installation and on each push that
changes a dependency file.

Each subscriber lists a `repository`, the `integrations` it uses (names from
`sources.json`) and `since`: only events detected from then on are sent, so
subscribing does not replay history. Rules:

- live events only (backfill is never sent), each `(event, repository)` pair
  once, recorded in `data/notified.txt` as it is accepted;
- not to a repository already on the released version: `subscribe` records
  each integration's exact pin (`"versions": {"openai": "3.36.0"}`, the lowest
  when several files pin it, none when any declaration is unpinned), and a
  release at or below it is skipped and counted as up to date;
- an event waits until `manifest` has processed it, so its envelope carries
  its evidence documents (watch-only streams are sent at once);
- a failed dispatch is not recorded and is tried again on the next run.
  Dispatches are not retried within a run: each accepted request starts a
  workflow run.

Sending needs `BRIDGEWATCH_DISPATCH_TOKEN` in `.env`: a fine-grained token
with **Contents: read and write** on the subscribed repositories only (GitHub
requires write access to send a dispatch). It is kept separate from the
read-only `GITHUB_TOKEN` so that polling never holds write access.

Each subscriber also chooses how changes are delivered with `"delivery"`:
`"dispatch"` (the default, described above: the repository's own workflow
receives the envelope) or `"hosted"`: `notify` writes
`{"repository": ..., "envelope": ...}` to `data/outbox/`, and BridgeWatch's
analysis worker (`bridgewatch-agent-analyze`, pipeline stage 5) clones the
repository, runs the agent and reports the verdict as an issue on it. Hosted
delivery needs no dispatch token; the repository needs no workflow or model
key. See the [agent README](../agent/README.md#hosted-analysis).

`subscribers.json` and the token stand in for a GitHub App: installing an App
would record the subscription (from the repository's dependency files) and
provide a short-lived token per repository, with the same dispatch and
payload. Exit codes: 0 sent or nothing to send, 1 a dispatch failed, 2 a
broken `subscribers.json` or a missing token.

## Running in Docker

From the repository root (the `monitor` service in `compose.yaml`):

```bash
docker compose build monitor
docker compose run --rm monitor backfill   # once, to fill the history
docker compose up monitor                  # check, then manifest, then exit
docker compose run --rm monitor check --only twilio-oai   # any other command
```

The container is a one-shot job: with no arguments it runs `check` and then
`manifest` (even if `check` reported a failing stream) and exits with
`check`'s failure code if there was one. Scheduling happens outside it.

- **Credentials:** `GITHUB_TOKEN` is passed at run time from the root `.env`
  through compose's `env_file`; it is never copied into the image, and
  `.dockerignore` keeps `.env`, `data/`, `.venv` and tests out of the build.
- **Data:** the named volume `monitor-data`, mounted at `/data/monitor`
  (`MONITOR_DATA_DIR`). It is separate from `monitor/data/` on your machine,
  so a container run never competes with the local hourly job. It starts
  empty; run `backfill` once.
- **Handoff to ingestion:** the `rag` service mounts the same volume
  read-only at `/data/monitor`, so ingestion can read manifests inside
  Docker: `docker compose exec rag python scripts/ingest.py --manifest
  /data/monitor/manifests/<file>.json --repo-id upstream-monitor`.
- The image runs as an unprivileged user, `app`.

## Running hourly on macOS

`launchd` (macOS's job manager) runs the whole documentation pipeline every
hour on the hour with [`scripts/run-pipeline.sh`](scripts/run-pipeline.sh):

1. `check` records new upstream changes;
2. `manifest` turns new events into a manifest (it writes nothing and makes no
   requests when nothing is new);
3. `notify` delivers new changes to subscribed repositories (see above):
   dispatches, or messages in `data/outbox/` for hosted analysis;
4. every manifest not yet listed in `data/ingested_manifests.txt` is ingested
   into the RAG collection `upstream-monitor` (`rag/scripts/ingest.py`), oldest
   first. A manifest is added to that ledger only after it was ingested, so a
   failed ingestion (Docker not running, expired Google login, network) is
   retried on the next run.

Ingestion reaches Cloud SQL through the proxy at `PGHOST:PGPORT` from `.env`.
If none is running there, the script starts a temporary proxy container and
removes it afterwards; when nothing is pending (most hours), Docker is not
needed. Ingestion also needs `gcloud auth application-default login`; on
networks where Google's IPv6 routes stall, set `BRIDGEWATCH_FORCE_IPV4=1` in
`.env`. The script can be run by hand the same way.

If the Mac is asleep on the hour, launchd runs the job once on wake; missed
hours are not replayed. Runs only happen while you're logged in, so expect
gaps when the laptop is closed; each poll record has its real `checked_at`.

Save this as `~/Library/LaunchAgents/com.bridgewatch.monitor-pipeline.plist`,
replacing `/PATH/TO` with your checkout's location:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.bridgewatch.monitor-pipeline</string>
    <key>ProgramArguments</key>
    <array>
        <string>/bin/sh</string>
        <string>/PATH/TO/ac215_bridgewatch/monitor/scripts/run-pipeline.sh</string>
    </array>
    <key>StartCalendarInterval</key>
    <dict>
        <key>Minute</key>
        <integer>0</integer>
    </dict>
    <key>StandardOutPath</key>
    <string>/PATH/TO/ac215_bridgewatch/monitor/data/logs/pipeline.log</string>
    <key>StandardErrorPath</key>
    <string>/PATH/TO/ac215_bridgewatch/monitor/data/logs/pipeline.log</string>
</dict>
</plist>
```

```bash
mkdir -p data/logs
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.bridgewatch.monitor-pipeline.plist   # turn on
launchctl kickstart gui/$(id -u)/com.bridgewatch.monitor-pipeline                                # run once now
launchctl print gui/$(id -u)/com.bridgewatch.monitor-pipeline | grep -E "runs|last exit"         # status
tail -n 30 data/logs/pipeline.log                                                                # recent runs
launchctl bootout gui/$(id -u)/com.bridgewatch.monitor-pipeline                                  # turn off
```

Replacing the earlier check-only job (`com.bridgewatch.monitor-check`): turn it
off with `launchctl bootout gui/$(id -u)/com.bridgewatch.monitor-check`, then
delete its plist, so `check` is not run by two jobs. Its old log,
`data/logs/check.log`, is kept as history.

Don't run `check` or the pipeline by hand on the same data folder while a
scheduled run is in progress; runs are not coordinated. For experiments, use
`--data-dir`.

## Data files

Written to `monitor/data/` (gitignored), one run at a time:

| File | Written how | Contents |
|---|---|---|
| `state.json` | Replaced atomically each run | What was last seen per stream: `etag`, `last_sha` (commits), `seen_release_ids` (releases), `last_checked_at`, `last_changed_at` |
| `events.jsonl` | Appended | One line per upstream change. Each run appends oldest first, but backfilled history lands after live events, so sort by `occurred_at`. Read by `fetch` and the scheduling model |
| `manifest_state.json` | Replaced atomically each `manifest` run | Per stream, the newest event processed; per document, the last version handed to ingestion (`blob_sha`) |
| `manifests/<time>.json` | Written once per `manifest` run that found something | Document versions for ingestion |
| `ingested_manifests.txt` | Appended by `scripts/run-pipeline.sh` after each successful ingestion | Names of manifests already ingested; any manifest not listed is ingested on the next run |
| `subscribers.json` | Written by `subscribe` (replaced whole); read by `notify` and, read-only, by the dashboard | The subscribed repositories, their integrations, delivery, `since` and pinned versions |
| `notified.txt` | Appended by `notify` after each delivery | `<event_id> <owner/repo>` per delivery; remove a line to send that event again |
| `outbox/` | Written by `notify` for hosted subscribers; read by `bridgewatch-agent-analyze` | One message per (event, repository); handled ones move to `outbox/done/`, unusable ones to `outbox/failed/` |
| `polls.jsonl` | Appended | One line per check, changed or not: `status`, `new_events`, `bytes` (compressed, as transferred), `duration_ms`, `ratelimit_remaining`, `baseline`, `gap`, `error` |

Event fields: `event_id` (stable hash of stream and ref, so a repeated
detection is skipped), `source_id`, `integration`, `source_kind`,
`repository`, `stream`, `path`, `ref` (commit SHA or release tag), `title`,
`occurred_at` (commit's committer date or release's publish date),
`detected_at` (when the monitor recorded it), `url`, `prerelease`, and
`origin`: `"check"` if noticed live, `"backfill"` if reconstructed from
history. `detected_at - occurred_at` is a detection delay only for `check`
events; anything measuring delay must filter on `origin`. Events recorded
before `origin` existed load as `"check"`.

`analysis/explore_history.py` (not part of the monitor) summarizes the last
year of `events.jsonl` into a CSV of update timestamps and two charts:
`uv run --with matplotlib python analysis/explore_history.py`.

`gap: true` means some changes since the previous check may be missing:
the last seen commit was not found within 300 commits (or upstream history
was rewritten), or no release on the latest page had been seen before.

Saves happen in the order events, polls, state, so an interrupted run is
harmless: the next run detects the same changes again and skips the ones
already recorded. A corrupt `state.json` stops the monitor with an error
rather than silently starting over.

## Data versioning and provenance

Every piece of data the monitor hands on can be traced to an exact upstream
version and reproduced:

- **Upstream versions are pinned.** Each event names an exact commit SHA or
  release tag. Each manifest entry's `source_uri` points at a raw file at a
  fixed commit (release tags are resolved to their commit, since tags can be
  moved), so downloading it later returns the same bytes.
- **Content identity.** Each document version carries `blob_sha`, git's hash
  of its content; ingestion adds its own `content_hash` of what it downloaded.
- **Stable ids.** `event_id` is a hash of stream and ref, so the same change
  always has the same id, whichever command records it. `document_key`
  (`repository:path`) groups all versions of one file; ingestion marks the
  one with the latest `committed_at` as current.
- **Dataset snapshots.** Each manifest is an immutable, timestamped file:
  the exact set of document versions given to ingestion in that run.
  `manifest_state.json` records the last version of each document handed
  over. So the data a `rag` ingestion used is precisely the manifest it was
  given.
- **Code versions.** The container image is built from a git commit; ingestion
  records the embedding model and `chunker_version` with every document.

We don't use DVC: the monitor's data consists of references to upstream git
content that is already content-addressed (commit SHAs, blob hashes), so
pinning those gives the same reproducibility without copying gigabytes of
specs. The monitor's own records (`events.jsonl`, `polls.jsonl`) are
append-only, so earlier records never change.

Example inputs, outputs and logs from real runs: [`examples/`](examples/).

## Tests

```bash
uv run pytest
```

Tests never touch the network. `tests/fixtures/github/` holds trimmed real
GitHub responses, recorded 2026-10-17, which pin the field names the client
reads.
