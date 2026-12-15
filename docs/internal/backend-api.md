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
# Production (GKE), through the dashboard's proxy:
curl -X POST https://bridgewatch.dev/api/search -H 'Content-Type: application/json' \
  -d '{"query":"What changed in the openai Python SDK chat completions?","provider":"openai","limit":5}'

# Milestone 3's Cloud Run service required an identity token:
curl -X POST "$SERVICE_URL/search" -H 'Content-Type: application/json' \
  -H "Authorization: Bearer $(gcloud auth print-identity-token)" \
  -d '{"query":"What parameters can I provide when creating a Stripe customer?","provider":"stripe","limit":5}'
```

Invalid requests return 422. Unavailable database/embedding services return 503
with a generic error. Every response includes `X-Request-ID` and
`X-Corpus-Version`. Structured request logs include route, status, duration,
request ID and deployment/corpus metadata; authorization and query text are
excluded from these request records.

The upload endpoints below (`/repos`) serve the dashboard's ZIP-upload page,
the Milestone 4 flow; connected GitHub repositories use `/subscriptions` and
`/repositories/...` instead. They return 503 when `UPLOADS_ENABLED=false`, the
setting Milestone 3's Cloud Run deployment used. Local Compose keeps uploads in
the `repo-data` volume; the GKE deployment mounts no upload volume, so uploads
there are not durable.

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

The repositories connected to Bridgewatch, for the dashboard's **Repositories**
page (`/api/subscriptions` through the proxy). Read-only: it reads the
monitor's `subscribers.json` (`BRIDGEWATCH_SUBSCRIBERS_PATH`), the review
worker's records (one file per repository in `outbox/reports/`, plus the older
shared `outbox/reports.jsonl`, `BRIDGEWATCH_SUBSCRIPTION_REPORTS_PATH`) and the
monitor's `sources.json`. On GKE these files are in the state bucket, mounted
read-only at `/data/monitor`; Compose mounts `monitor/data` at
`/data/subscriptions`.

```json
{"configured": true,
 "install_url": "https://github.com/apps/bridgewatch-ac-215/installations/new",
 "supported": [{"integration": "openai", "ecosystem": "pypi", "name": "openai", "repository": "openai/openai-python"}],
 "subscriptions": [{"repository": "owner/name", "url": "https://github.com/owner/name",
   "integrations": ["openai"], "versions": {"openai": "3.36.0"}, "since": "2026-12-14T00:00:00Z", "notes": "...",
   "app_connected": true, "review": {"state": "ready"},
   "reports": [{"id": "1f2b51d0a9c4e7b3", "event_id": "...", "change": "openai 3.36.0 → 3.68.0",
                "kind": "pull_request", "verdict": "affected", "opened": true,
                "issue_url": "https://github.com/owner/name/pull/1", "reported_at": "2026-12-14T16:55:00Z",
                "has_detail": true}]}]}
```

- `configured` is false when no subscriber list is mounted (an empty state);
  an unreadable list returns 503 rather than an empty list.
- `supported` lists the packages Bridgewatch watches; `install_url` is the
  GitHub App's install link (null when `BRIDGEWATCH_APP_SLUG` isn't set).
- `review.state` drives the **Review now** button: `ready`, `reviewing` (a
  review is queued or running) or `cooldown` (with `available_at`; at most one
  review per repository per 30 minutes). The button itself posts to
  `POST /api/review`, which the GitHub App **webhook** service serves, not
  this API.
- Each subscription carries its latest reports, one per upstream change,
  newest first. `kind` is `pull_request`, `issue` or `none` (not affected:
  nothing posted, so `issue_url` is null). Internal routing fields
  (`delivery`, `installation_id`) are not returned.

## GET /repositories/{owner}/{name}

One connected repository, for its dashboard page: each watched package with
the version the repository pins, the latest release and a status, plus the
review history. 404 if the repository isn't connected; 400 for an invalid
name.

```json
{"repository": "owner/name", "url": "https://github.com/owner/name", "since": "...",
 "app_connected": true, "review": {"state": "ready"},
 "packages": [{"integration": "httpx", "ecosystem": "pypi", "package": "httpx", "upstream": "encode/httpx",
               "pinned": "0.27.2", "assumed": false, "latest": "0.29.0", "status": "affected",
               "review": {"id": "...", "kind": "pull_request", "issue_url": "...", "reported_at": "...", "verdict": "affected"}}],
 "reviews": [{"id": "...", "change": "httpx 0.27.2 → 0.29.0, pydantic 1.10.13 → 2.14.4", "kind": "pull_request", "has_detail": true}]}
```

`status` is one of `reviewing`, `affected`, `up_to_date`, `blocked`,
`not_affected`, `reported`, `update_available` or `unknown`; the rules are in
`rag/src/bridgewatch_rag/repositories.py`. `assumed` marks a package the
repository doesn't pin, taken as the latest version when it connected. Latest
versions come from PyPI and npm.

## GET /repositories/{owner}/{name}/reviews/{review_id}

One review in full, for its dashboard page: the fields of a report line plus
`report` (the agent's markdown report), `diff` (the proposed change, one item
per file), `commit` (the repository commit reviewed) and `tool_calls` (how
often the agent used each tool). `review_id` is the 16-character `id` from the
lists above; an unknown id returns 404.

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
