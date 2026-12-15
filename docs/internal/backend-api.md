# Bridgewatch backend API

Source: rag/src/bridgewatch_rag/main.py

## GET /health

Returns a JSON object containing status "ok" and service "rag".

The dashboard uses this endpoint to check backend connectivity.

This endpoint checks the process only. A successful `POST /search` verifies
the model and database path. `GET /version` reports the source commit, deployed
revision, corpus version, embedding model and retrieval mode.

## POST /search

Accepts JSON with `query` (required, 1–2000 characters), optional `provider`,
`source_type` (`external`, `internal`, or null; default `external`), and `limit`
(1–20; default 5). Returns `query` and ranked `results` containing passage
content, source URLs, ranking information and document provenance. Search uses
Vertex query embeddings with Cloud SQL, or BGE embeddings with local pgvector.
Pass `package_name` and `ecosystem` together for a declared dependency. The
server checks the document's package metadata. `sdk_version`, `api_version`
and `commit_sha` are exact filters that can select historical snapshots.
Without those filters search selects current documents.

`min_similarity` in [-1, 1] applies to each candidate's cosine similarity
before the final limit. A query with no qualifying candidates returns HTTP 200
with an empty results array. The API defaults to the server's
`RETRIEVAL_MIN_SIMILARITY`, which is unset on a fresh installation. Multiple
qualifying chunks retain distinct ranks, citation URIs and positions. With
`RETRIEVAL_RERANK=true` the local cross-encoder reorders the candidate pool and
returns a separate `rerank_score`. This option requires the RAG local extra.

```bash
curl -X POST "$SERVICE_URL/search" -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
  -d '{"query":"What parameters can I provide when creating a Stripe customer?","provider":"stripe","limit":5}'
```

Invalid requests return 422. Unavailable database/embedding services return 503
with a generic error. Every response includes `X-Request-ID` and
`X-Corpus-Version`. Structured request logs include route, status, duration,
request ID and deployment/corpus metadata; authorization and query text are
excluded from these request records.

Repository endpoints below return 503 when `UPLOADS_ENABLED=false`, the setting
used for the Cloud Run search deployment. Local Compose retains repository
uploads. Durable repository storage is required before enabling that workflow
across Cloud Run instances.

## POST /repos

Accepts a multipart file field named file.

The handler generates a UUID repository ID, creates a directory under
REPO_STORAGE_DIR, saves the uploaded archive, and extracts it into a
src subdirectory.

Only the base name of the uploaded filename is used. If the archive cannot be
unpacked, the repository directory is removed and the endpoint returns 400.

Returns a JSON object containing repo_id, archive, and file_count.

The handler stops after archive extraction; the dashboard then calls
GET /repos/{repo_id}/dependencies, POST /search and the agent's POST /analyze.

## GET /repos

Lists the repositories found under REPO_STORAGE_DIR, newest first. Returns
container (the RAG container's hostname), storage_dir, and repos. Each repo
has repo_id, archive, path, uploaded_at, file_count, and total_bytes.

The dashboard uses this endpoint to show which uploads are stored in the RAG
container.

## GET /repos/{repo_id}

Returns one repository's summary plus files: the extracted files under src,
each with a relative path and size. At most 1000 files are listed; truncated
is true when more exist. Unknown or malformed IDs return 404.

## GET /subscriptions

The repositories subscribed to upstream changes, for the dashboard's
Subscriptions page (`/api/subscriptions` through the proxy). Read-only: it reads
the monitor's `subscribers.json` (`BRIDGEWATCH_SUBSCRIBERS_PATH`, default
`/data/subscriptions/subscribers.json`) and the hosted analysis worker's
`reports.jsonl` (`BRIDGEWATCH_SUBSCRIPTION_REPORTS_PATH`, default
`/data/subscriptions/outbox/reports.jsonl`). Compose mounts the monitor's data
folder (`monitor/data`, where both live) read-only at `/data/subscriptions`.

```json
{"configured": true, "subscriptions": [{"repository": "owner/name", "url": "https://github.com/owner/name",
  "integrations": ["openai"], "delivery": "hosted", "since": "2026-11-26T00:00:00Z", "notes": "...",
  "reports": [{"event_id": "...", "change": "openai release v3.60.0", "opened": true,
               "issue_url": "https://github.com/owner/name/issues/1", "reported_at": "2026-11-30T20:40:00Z"}]}]}
```

`configured` is false when no subscriber list is mounted (an empty state). Each
subscription carries its five latest reports, newest first; report lines that
are malformed or don't link to `https://github.com/` are skipped. An unreadable
subscriber list returns 503 rather than an empty list.

## GET /security/reports

Returns the latest saved security display reports, using `schema_version: 1`.
The dashboard can fetch `/api/security/reports` through the existing proxy.
The local upload API reads `MONITOR_DATA_DIR/security.sqlite3`. In GitHub App
mode it reads `BRIDGEWATCH_SECURITY_SNAPSHOT` and filters results to the
current subscriber list. The response also includes `github_repositories`
for pending and scanned repositories. Polling does not initiate work.

For unchanged reports the hosted worker writes a companion file with
`.heartbeat.json` appended to the snapshot path. The API accepts a newer
scan time only for the same snapshot ID and never advances a failed feed's
last success. Missing, mismatched or invalid heartbeats leave the snapshot's
original expiry in effect. The ID stays internal.

The monitor writes the display projection after scans. For existing data from
before this feature, run `security-status` using the updated monitor image
once to generate it without re-scanning.

| Field | Frontend use |
| --- | --- |
| `status` | Coverage banner: `not_scanned`, `complete`, `incomplete`, or `stale`. A complete scan may still have emergency findings. |
| `checked_at`, `generated_at`, `freshness` | Last scan timestamp, response timestamp, and freshness expiry. Freshness is recomputed on every request (15-minute limit). |
| `scan_complete` | Historical scan completion; use `status` for current coverage. |
| `feeds[]` | Source badges with `status`, `last_success_at`, and any `error`. An `ok` badge describes the last source check; the global stale banner still applies. |
| `errors[]` | Current worker/source coverage problems, not historical events. |
| `repositories[]` | Repository reports, including manually assigned CLI IDs. |

Each repository contains `repo_id`, `checked_at`, `status`, `scan_complete`,
`errors`, inventory counts, a `summary`, and sorted `findings`. Its status can
also be `inactive` when it was not included in the latest worker run.

New reports add `inventory.coverage` (`resolved` or `partial`), `manifests`,
`files[]` (`path`, `kind`), and `issues[]` (`file`, `reason`, optional `package`
and `requirement`). Manifest-only scans can contain actionable findings while
remaining incomplete because transitive dependencies or version ranges are
unresolved. Show these issues even when no findings were found. These fields
are additive to schema version 1; older saved reports may omit them.

`inventory.version_counts` groups recorded versions into `resolved` (lock),
`declared` (pin), `sbom` and `estimated`, plus `unresolved` declarations.
Hosted findings can include `remediation` with `status` set to `monitoring`,
`queued`, `analyzing`, `review` or `pr`, plus optional `target` and `url`.
The optional repository field `resolved_remediations` lists packages, target
versions, advisory IDs and PR links confirmed by later scans. Display links
only for the matching repository. A PR is a proposal and requires human
review. These fields add no public write endpoint.

The hosted snapshot omits inventory files and package names in coverage
issues. The complete SBOM remains private to the worker.

`package.version_basis` distinguishes `resolved`, `declared`, `sbom`,
`estimated` and `range`. The legacy field `installed_version` carries the
checked value, including the expression itself for a range. The value does
not attest to deployment. `summary.potential` counts potential matches and
fully affected declarations.

`summary.findings`, `summary.by_priority`, and `summary.by_severity` count
unique advisory/package/version combinations within that repository.
`summary.finding_occurrences` counts their dependency-file locations. Thus the same
emergency advisory in two lockfiles counts as one emergency finding and two
occurrences. `summary.known_exploited` counts findings with KEV evidence.

Each finding contains:

- Stable `id`, `advisory_id`, `aliases`, and `title`.
- `package`: ecosystem, name, and `installed_version`.
- `severity` and `priority` (`emergency`, `expedite`, `investigate`, `review`).
- `applicability` can be `affected`, `potential`, `affected_by_declaration`
  or `needs_review`. Only the first represents a confirmed version match.
- `known_exploited`, all `locations`, and `occurrence_count`.
- `reported_fixed_versions`: advisory-provided candidates that require validation.
- `action`: code, display label, waiting-period bypass, required validation,
  and `automatic_update: false`.
- Compact `sources` provenance and deduplicated HTTP(S) `references` for an
  expandable detail panel. Render source/advisory content as text, not raw HTML.

Findings are ordered by priority, severity, package, advisory ID, and version.
Use `id` as the UI key. A useful layout is a coverage banner, priority-count
cards, source badges, and a findings table with package/version, severity,
applicability, locations, and next action. Keep reference links in row details.

The full TypeScript contract is in
[`dashboard/src/types/security.ts`](../../dashboard/src/types/security.ts).
See a complete [synthetic JSON response](../../monitor/examples/security-report.sample.json)
and its [readable CLI equivalent](../../monitor/examples/security-report.sample.txt).
The display contract deliberately excludes event histories, raw advisory
payloads, and upgrade-gate inputs. Use `security-events` for event consumers
and `security-status --format raw` for the upgrade gate.

With no saved scan, the endpoint returns 200 with `status: "not_scanned"` and
an empty repository list. This is not a successful scan with zero findings.
Unreadable, corrupt, unsupported, or legacy unprojected report storage returns
503. Responses use `Cache-Control: no-store`; polling the API only refreshes
the saved report and does not schedule work.

## GET /security/reports/{repo_id}

Returns the same envelope with only the requested repository. Accepts both
GitHub `owner/name` paths, uploaded UUIDs and CLI IDs such as `bridgewatch`; lookup uses a parameterized
database query/projection filter, never a repository-ID-derived filesystem path.
Returns 404 if no scan is recorded for that ID, including a newly uploaded
repository awaiting its first security scan. The frontend should show a pending
state until the fixed security worker discovers it.

## GET /repos/{repo_id}/dependencies

Extracts the repository's dependencies from requirements*.txt, pyproject.toml
(PEP 621, dependency groups, Poetry) and package.json, skipping node_modules,
virtualenvs and build output. Returns repo_id and dependencies; each has name,
ecosystem (pypi or npm), specifier, version (the pin or lower bound), pinned,
manifest, latest_version and query, the breaking-change question sent to
POST /search.

latest_version is the newest release among the documents ingested into the
monitor's collection (MONITOR_COLLECTION, default upstream-monitor; returned
as versions_from) whose metadata lists the package under packages. Versions
are compared numerically and prereleases are ignored. It is null for packages
no monitored source declares. If the database cannot be reached, the
dependencies are still returned, all without latest_version, and
versions_error says why. Unknown or malformed IDs return 404.
