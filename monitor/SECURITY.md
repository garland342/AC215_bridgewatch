# Emergency vulnerability monitoring

Security monitoring runs on a fixed five-minute cadence, independently of the
ordinary release monitor and the planned adaptive scheduler. A critical,
applicable vulnerability, known exploitation, malware, or an explicit urgent
vendor advisory produces an emergency event. Emergencies bypass the release
stabilization period; they never bypass candidate validation.

## GitHub App repositories

The hosted dashboard uses the same `subscribers.json` for Repositories and
Security findings. The existing webhook owns that list. The security worker
reads it every five minutes without changing subscriptions. A repository appears as awaiting a scan until its first result.
The API checks the current list on every request, so removed entries disappear
from both the collection and individual reports. The dashboard polls every
30 seconds. The worker retains historical scans on its own disk.

**Public demo.** Every listed repository's findings, dependency versions and
file locations are visible to anyone who can reach the dashboard, even for
private repositories. Package names and resolved versions go to external
advisory services. Connect only repositories suitable for public demonstration.

The worker requests a repository-scoped GitHub App token with read access to
contents. It checks the default branch commit on each pass and reuses the
parsed inventory when the commit is unchanged. For a new commit, it compares
the paths, modes and Git blob IDs of supported dependency files, SBOMs,
npm configuration markers and requirements includes. It tracks missing
includes too. Advisory matches refresh every five minutes even if no files change. It fetches dependency files and local requirements includes into a
temporary directory, with limits of 500 files, 20 MiB per file and 100 MiB
total per repository. It never runs repository code. Missing App access,
unsupported dependency inputs and feed outages produce incomplete coverage.

### Version evidence and privacy

The worker reads dependency files directly through the GitHub App. It needs no
dependency graph export. With only `requirements.txt`, exact pins are checked
against advisories, ranges are assessed where possible and unknown versions
remain unresolved unless a public estimate is available.

The worker also reads committed SPDX 2.x and CycloneDX JSON files named
`sbom.json`, `bom.json`, `spdx.json`, `cyclonedx.json` or ending in
`.spdx.json`, `.cdx.json`, `.cyclonedx.json` or `.sbom.json`. Only supported
versioned PyPI and npm package URLs contribute exact components. Qualified,
unversioned and unsupported identifiers are skipped. Identical package
versions from a manifest pin or lock take precedence over SBOM evidence.
The worker keeps the normalized CycloneDX 1.6 inventory under
`cyclonedx:owner/repository` in its own SQLite store. No download is exposed.
The public snapshot includes aggregate evidence counts, coverage problems
and findings. It omits the inventory file list and package names in coverage
issues. No build system or container registry integration is required.

Only a fresh GitHub response confirming the same repository is public enables
registry estimation. A failed visibility check also prevents reuse of cached
estimates. The separate Python process runs with an empty environment and an
empty working directory. It reads public PyPI and npm metadata, without
installing packages or executing project code. It chooses a recent stable
candidate per compatible requirement and follows ordinary dependencies
breadth first. The process checks at most 32 requests for package versions
per repository with a 20-second timeout. Results are cached by resolver inputs
and worker environment for up to a day. Timeouts leave coverage partial.

Estimates model the worker environment. Python candidates need a non-yanked
wheel compatible with its Python version constraint. An incompatible project
`requires-python` skips estimation in that scope. The estimator cannot
establish platform compatibility, solve every cross-package conflict, select
optional extras or reconstruct the deployment. Treat estimates as hypothetical.

Range comparisons use PEP 440 and stable npm release intervals. Public GitHub
repositories can use GitHub advisory ranges in addition to the local CVE
index and configured vendor ranges. OSV gets only concrete versions. The
report distinguishes complete overlap, partial overlap and unknown
applicability. Even a completely affected declaration does not prove an
installed version. Ranges, estimates and SBOM-only matches are investigation
items and cannot trigger emergency priority, scheduler interruption or
waiting-period bypass. They do not make incomplete scans pass the gate.

The evidence bar counts distinct ecosystem/package/version combinations
plus unresolved declarations by package and file. Its recorded percentage
includes locked, pinned and SBOM versions. Estimates and unresolved entries
are excluded from the numerator. Unknown or malformed files can hide
additional dependencies, so even 100% can coexist with partial coverage.

### Hosted deployment

CD supplies the monitor image tag in `k8s/security.yaml` and rolls out one
`security-monitor` Deployment. Manual deployments must replace `release-tag`
with the built monitor image tag. The worker uses the existing pipeline
identity and GitHub secrets. A 10 GiB persistent disk holds SQLite, the
CVE index and inventory cache. The worker requests 125m CPU, 768 MiB memory
and 4 GiB ephemeral storage. Check actual requests and peak memory during the
first full CVE import on the target cluster.

The hosted worker uses `--state-bucket bridgewatch-511901-state` and the
Google Cloud Storage client with the existing workload identity. It reads
`subscribers.json` into a private temporary directory. A download failure
leaves the last publication untouched. No other workload's mount changes.

Deploy the API and worker together. The worker writes `security-report.json`
when the public report changes. For unchanged display reports it refreshes
`security-report.json.heartbeat.json` with the matching content ID and
scan timestamp. The API reads both through its existing mount using
`BRIDGEWATCH_SECURITY_SNAPSHOT`. An older API ignores heartbeats and may
flag unchanged reports as stale. No Cloud SQL connection is required for
security monitoring. Initial CVE indexing can take longer than one interval.
The worker publishes partial results before indexing begins.

### Security drafts

The hosted manifest enables `--security-drafts` on the scanner and
`BRIDGEWATCH_SECURITY_DRAFTS=1` on the hourly agent. Local scans do not
publish requests. To pause new security drafts, remove the agent flag from
the pipeline template and roll out the change. Already running Jobs retain
their environment. Removing the scanner flag stops queue refreshes too.

Each final scan considers **existing and new** findings. The scanner matches
ecosystem and package against notification-enabled entries in
`monitor/sources.json`. The repository must have a hosted subscription for
the same integration. The agent independently checks the published registry,
current roster and GitHub App access. No public endpoint starts a review.

Confirmed high or critical findings and known exploited findings qualify
when an advisory names a stable upgrade. The worker groups advisories for
the same repository, package and version. It considers up to eight upgrades
in version order and checks the candidate against OSV, GitHub, the CVE index
and configured vendors. A shared feed failure prevents new work. A partial
manifest can still support an exact pin. Estimates, ranges, indirect lock
entries, unsupported packages and missing fixes remain informational.

The scanner writes the current pending set to `outbox/security/queue.json`
in the existing state bucket. It replaces obsolete entries on each scan.
The hourly worker consumes it within the existing three-review limit when
the pipeline reaches the worker step. Pending ordinary upgrade reviews take
precedence for the same integration. Work older than 15 minutes or from a
different checkout is skipped. The worker looks for overlapping open PRs
before spending model tokens. Results in `outbox/security/results/<id>.json`
survive retries and unrelated pushes. A result stuck analyzing for over
15 minutes requires review. Check the result and GitHub before manually
requeuing a held upgrade. There is no automatic paid retry.

The worker edits simple exact pins in `requirements*.txt`, standard
`pyproject.toml` dependencies and `package.json`. It resolves metadata in
a temporary directory without repository scripts, builds or credentials,
regenerates adjacent `uv.lock` or `package-lock.json` when present, and checks
newly resolved versions against OSV. Other lock types, unsupported inputs,
unresolved dependencies and conflicts require manual review. For private
repositories, registry resolution of direct declarations is restricted to
supported public package names. Dependency names outside that set can
therefore hold a private project for review.

Simple updates use no Gemini. Major upgrades and minor changes on a 0.x
line may use one request to the configured Flash model, with at most 20
matching snippets, 10,000 prompt characters and 1,536 output tokens. There
are no model fallbacks or tool loops on this path. Uncertain responses or
invalid edits hold the change. The worker checks proposed Python and
JavaScript syntax and never runs application tests in its authenticated pod.

Security branches are separate from ordinary reviews. New PRs are drafts.
Review the diff and run project CI before merging. The deployment gate
remains separate. Once a later scan sees the target version without a
remaining finding for the package, the dashboard can show the fix as resolved.

### Local GitHub App mode

With a demo subscriber list in `monitor/data/subscribers.json` and
`BRIDGEWATCH_APP_ID`, `BRIDGEWATCH_APP_PRIVATE_KEY` and `GITHUB_TOKEN`
in the local environment file, use the Compose overlay from the project root.

```bash
docker compose -f compose.yaml -f compose.security.yaml up --build -d security-monitor rag dashboard
```

The overlay replaces upload discovery and keeps GitHub scans on a separate
volume. The security worker accepts `--github-subscribers PATH --snapshot PATH`
with either `security-check` or `security-watch`. The API serves the collection
at `/security/reports` with a `github_repositories` list and individual scans
at `/security/reports/{owner}/{name}`. Without the overlay, the local ZIP
workflow below still reads its SQLite reports.

## Start the upload worker

From the repository root:

```bash
docker compose up --build -d security-monitor
docker compose logs -f security-monitor
```

The worker discovers uploaded repositories at `/data/repos/<id>/src` on every
scan. It reads that volume without write access and stores security data in
`monitor-data`, separately from the release monitor's files. The initial run
downloads the official full CVE archive (currently hundreds of MB) and builds
a local index. Allow several GB of disk and time for that initial import;
later runs fetch the CVE delta log and changed records. No live bootstrap is
part of the test suite.

Package findings are persisted before the initial CVE download starts, so
already-known emergencies can be assessed while CVE coverage initializes.
The upgrade gate remains closed until all configured checks complete.

For one local check, run from `monitor/`:

```bash
uv sync --locked
uv run --env-file ../.env bridgewatch-monitor security-check \
  --repo bridgewatch=.. --data-dir /tmp/bridgewatch-security
```

`--repo ID=PATH` is repeatable. Alternatively, pass `--repos-dir PATH` for the
uploaded-repository layout. `security-watch` accepts the same arguments and
`--interval 300`; intervals must be between 60 and 600 seconds. The worker
continues after emergency findings or source errors. Only one security scan
may use a data directory at once. It can run beside the ordinary monitor.

Set `GITHUB_TOKEN` in the root `.env` for GitHub API capacity. Public advisory
queries need no extra repository permissions. The credential is sent only to
`api.github.com`. The adapters submit package names and resolved versions to
public vulnerability services; they do not upload source code.

Exit codes: `security-check` returns **0** for a complete scan without emergency
findings, **3** for a complete scan with emergencies, **1** for incomplete feed
or inventory coverage, and **2** for invalid configuration or concurrent runs.
Code 0 is not a claim that software is safe: noncritical/uncertain findings may
still exist. Read the repository snapshot before making an upgrade decision.

## Sources and coverage

| Source | Behavior |
|---|---|
| [Official CVE List](https://github.com/CVEProject/cvelistV5) | Full snapshot, then new **and modified** records from `deltaLog.json`; ten-minute overlap. Skip identical delta entries from the last successful replay. Advance the checkpoint only after storing all records. A gap outside the rolling log triggers another snapshot. A delta log over an hour old is a source failure. |
| [OSV](https://google.github.io/osv.dev/post-v1-querybatch/) | Query exact ecosystem/package/version combinations, shared across repositories. Follow per-query pagination and reuse details only for matching IDs and modification timestamps. Ignore withdrawn records. |
| [GitHub advisories](https://docs.github.com/en/rest/security-advisories/global-advisories) | Query relevant package names, including reviewed, unreviewed, and malware reports; revalidate every page using ETags when available. Index advisories by package and evaluate version ranges locally. |
| [CISA KEV](https://github.com/cisagov/kev-data) | Fetch the full catalog conditionally and join CVE aliases. Use CISA's official GitHub mirror if the canonical endpoint is unavailable. |
| Configured vendor JSON feeds | Match explicit package/version or API integration identifiers and process urgent notices without requiring a CVE ID. |

Supported lockfiles include `uv.lock` v1, `package-lock.json` v2/v3,
`poetry.lock`, `Pipfile.lock`, Yarn Classic v1 and modern npm-backed
`yarn.lock` entries, and `pnpm-lock.yaml` v6/v9. Unsupported sources and
malformed entries produce partial coverage. The scanner includes nested
lockfiles, npm aliases/scoped packages and transitive dependencies. An adjacent supported lockfile takes precedence over manifests;
workspace members recorded in an ancestor lock also use that lock. Unrelated
nested projects are inspected separately. A broken lockfile remains a coverage
error rather than silently falling back to a manifest.

Without a supported lockfile, the monitor can inspect declared dependencies:

| File | Checked | Reported as unresolved |
| --- | --- | --- |
| `requirements.txt` / `requirements*.txt` | Exact `==` pins, extras/markers, continuation lines and hashes; repository-local `-r` includes and `-c` constraints | Ranges, wildcard pins, unpinned names, unsupported pip options, unsafe includes, URL/VCS/path dependencies |
| `pyproject.toml` | Exact pins in PEP 621 dependencies/optional dependencies, build requirements, and dependency groups (including group references) | Ranges, dynamic dependencies, unsupported tool-specific/private sources |
| `package.json` | Exact SemVer pins in dependency, dev, optional, and peer sections; exact `npm:` aliases | Ranges, tags, workspace/local/Git/URL sources; `.npmrc` source configuration and overrides require a resolved lock |

For example, `requests==2.31.0` and `"lodash": "4.17.20"` can be queried by
name/version. `requests>=2.31` and `"lodash": "^4.17.20"` do not identify an
installed version. They appear in inventory issues and may receive separate
range assessments or hypothetical estimates as described above.
Constraints narrow requirements but never introduce additional packages.
Includes cannot escape the repository, follow symlinks, or fetch remote files.

**Manifest scans always have partial coverage**, including fully pinned
requirements: they do not establish the complete transitive dependency graph.
Usable pins still produce findings and emergency events. Unknown or failed
inventory portions preserve prior findings rather than silently clearing them.
The upgrade gate remains closed until complete, resolved scans are available.

The inventory conservatively includes dev/optional packages and all declared
Python marker branches. The worker environment is only a reference for estimation. A finding's `package.version_basis` distinguishes a `declared`
manifest pin from a `resolved` lockfile version. Neither proves deployment or
reachability. Re-scan candidate lockfiles after updates, including rollbacks.

Symlinked or oversized files, unsupported locks, and nonpublic sources produce
coverage errors. No repository code, package installers, or advisory-provided
commands are executed. Format references: [pip requirements](https://pip.pypa.io/en/stable/reference/requirements-file-format/),
[pyproject metadata](https://packaging.python.org/en/latest/specifications/pyproject-toml/),
and [npm package.json](https://docs.npmjs.com/cli/configuring-npm/package-json/).

CVE matches require a package URL, a recognized registry plus package name, or
an explicit operator-owned vendor/product mapping. Vendor prose and similar
names are not automatic matches. Unrecognized version schemes become
`investigate` findings when the product identity matches. `complete` means the
configured checks completed; it does not mean every vulnerability database
fully describes every package. Publication/indexing delays and undisclosed
vulnerabilities remain outside polling guarantees.

## Vendor mappings and hosted APIs

Use `--config /path/to/security.json`. Keep this configuration outside uploaded
repositories: it selects trusted feeds and product mappings. Example structure
(replace the illustrative names and URL with actual provider data):

```json
{
  "products": [
    {"ecosystem": "PyPI", "name": "example-sdk", "vendor": "Example", "product": "SDK"}
  ],
  "integrations": [
    {"repo_id": "my-repo", "name": "example-api", "version": "2026-10-01", "vendor": "Example", "product": "Hosted API"}
  ],
  "vendor_feeds": ["https://security.example.org/bridgewatch.json"]
}
```

Hosted integrations supplement that repository's lockfile inventory. They use
ecosystem `API`; CVE exact-version matches are supported, while vendor-specific
ranges require investigation. An SDK update is not assumed to repair a hosted
service. To use a config in Docker, mount it read-only and add `--config` to
the service command in a Compose override.

Vendor feeds must provide this normalized JSON contract. A provider without
such a feed needs a provider-specific adapter; the worker does not scrape
arbitrary security pages or infer urgency from prose.

```json
{
  "advisories": [{
    "id": "EXAMPLE-2026-001",
    "modified": "2026-10-31T12:00:00Z",
    "ecosystem": "API",
    "package": "example-api",
    "affected_versions": ["2026-10-01"],
    "severity": "critical",
    "urgent": true,
    "aliases": [],
    "fixed_versions": [],
    "references": ["https://security.example.org/notices/001"],
    "withdrawn": false
  }]
}
```

For PyPI/npm, `affected_range` may replace `affected_versions`. PyPI uses PEP
440 specifiers, npm uses npm ranges. Missing/unrecognized ranges require
investigation. Retain and update the same advisory ID for revisions, including
withdrawal. No fixed version means mitigation needs investigation, not that
the worker should install the latest release.

## Scheduler and agent handoff

State, CVE records, and the durable event outbox live in `security.sqlite3`.
Snapshots and their events commit in the same SQLite transaction. The first
scan emits already-existing applicable vulnerabilities. Repeated observations
emit nothing; revised evidence, KEV escalation, removals, and coverage failures
emit new events. CVE/GHSA/OSV aliases are joined while source evidence is kept.

Read health, a repository snapshot, and the outbox:

```bash
docker compose exec security-monitor bridgewatch-monitor security-status
docker compose exec security-monitor bridgewatch-monitor security-status --repo-id REPO_ID
docker compose exec security-monitor bridgewatch-monitor security-events --after 0
```

`security-check`, `security-watch`, and `security-status` now print a readable
report by default. Add `--format json` for the versioned frontend contract, or
`--format raw` for the original machine output. `security-events` remains the
unchanged scheduler outbox. These choices do not change scan policy or exit codes.

For an already-completed CLI scan, no new scan is needed to format it:

```bash
docker compose build security-monitor
docker compose run --rm security-monitor security-status --repo-id bridgewatch
docker compose run --rm security-monitor security-status --repo-id bridgewatch --format json
```

The display report groups the same advisory/package/version across lockfiles.
For example, the same `certifi` advisory in `monitor/uv.lock` and `rag/uv.lock`
appears as **one finding with two locations**. Both locations remain visible.
The raw scan/outbox still preserves each occurrence. Uncertain applicability
is shown as `needs_review`, with an action to confirm applicability. Reported
fixed versions are not automatically recommended upgrades.

The monitor persists this display projection atomically with its latest-run
metadata, alongside the raw snapshots. Opening `security-status` upgrades older
saved data to the display contract without fetching feeds. The RAG API reads
the projection from its existing read-only monitor volume:

```text
GET /security/reports
GET /security/reports/{repo_id}
```

Through the dashboard proxy, use `/api/security/reports`. Build/recreate the
RAG service to expose the new endpoints (`docker compose up --build -d rag`).
The frontend contract and rendering guidance are in
[the backend API documentation](../docs/internal/backend-api.md), with TypeScript
types in `dashboard/src/types/security.ts`. Open Security findings to see current results.

The outbox returns at most 1,000 events with a `next_after` cursor. The future
scheduler should persist that cursor **after** accepting the jobs, deduplicate
by `event_id`, and keep reading until caught up. For each finding with
`interrupt_scheduler: true`, immediately schedule assessment for that
repository, overriding its ordinary polling deadline. `bypass_wait: true`
allows skipping stabilization, subject to the gate below. Keep the security
worker and outbox consumer on fixed cadences; do not let the adaptive model
delay either. The repo does not yet contain that adaptive scheduler or an
autonomous deployment runner.

The worker honors source `Retry-After` and GitHub rate-limit reset times across
restarts. Those cooldowns are reported as incomplete coverage, not clean scans.

Failed feeds retain their previous findings and make the scan incomplete.
Removed/withdrawn findings emit `finding_no_longer_reported`; consumers must
reassess queued work rather than deploy from an old event. Unknown severity
is expedited for assessment. Critical but uncertain applicability triggers
investigation without authorizing a deployment.

`security-status` fails when the worker's last scan failed or is older than
15 minutes. Compose exposes this as container health. An external uptime/alert
system must monitor that health or command exit status: a dead process cannot
send its own stale-worker alert. Events and worker logs are local outputs;
Slack/email/paging delivery is not configured.

## Upgrade waiting and validation gate

Export current installed and candidate scans using
`security-status --repo-id REPO_ID --format raw`. The display JSON is not an
upgrade-gate input: it intentionally omits the full dependency inventory and
groups duplicate locations.
Scan the candidate in a **separate data directory**, using the same repository
ID. Both reports must be complete and fresh, and the candidate must have no
unresolved findings. Supported fixed versions in findings are candidates for
evaluation, not automatically selected compatible upgrades.

The validation runner must produce a report bound to the candidate's
`inventory_digest`:

```json
{
  "inventory_digest": "COPY_FROM_CANDIDATE_SCAN",
  "tests_passed": true,
  "dependency_resolution_passed": true,
  "artifact_verified": true,
  "rollback_reviewed": true
}
```

These fields are attestations from your trusted validation runner, not tests
performed by the monitoring CLI. Store reports as trusted deployment inputs.
The digest binds the resolved dependency inventory, not arbitrary source files.
`artifact_verified` must cover the actual artifact being deployed.

```bash
uv run bridgewatch-monitor security-gate \
  --installed installed.json --candidate candidate.json \
  --validation validation.json --released-at 2026-10-31T12:00:00Z
```

The default stabilization period is 72 hours (`--hold-hours`). An emergency in
the installed inventory bypasses only that period. Missing validation, stale
or incomplete scans, future release timestamps, and vulnerable/uncertain
candidates always hold the rollout. Return codes are 0 for eligibility, 3 for
a hold, and 2 for invalid inputs. Eligibility hands off to a staged rollout
workflow; this command does not patch code, run uploaded code, or deploy.

## Validation

```bash
uv run --locked pytest -q
```

Tests use synthetic HTTP responses and temporary databases. They cover
baseline findings, package matching, aliases, escalation, unknown applicability,
withdrawals/reintroduction, outages, pagination, CVE checkpoint replay and
snapshot import, scheduler cursors, stopped-worker detection, and the gate.

To verify the container integration from the repository root:

```bash
docker compose -f compose.yaml build monitor rag dashboard
python3 monitor/scripts/check-security-report-containers.py
```

This uses synthetic findings and isolated temporary containers, a private network,
and a temporary volume. It checks complete, stale, and incomplete reports through
the API's read-only mount and the dashboard's `/api` proxy, then removes its test
resources. It does not call live vulnerability feeds or cloud services.
