# Emergency vulnerability monitoring

Security monitoring runs on a fixed five-minute cadence, independently of the
ordinary release monitor and the planned adaptive scheduler. A critical,
applicable vulnerability, known exploitation, malware, or an explicit urgent
vendor advisory produces an emergency event. Emergencies bypass the release
stabilization period; they never bypass candidate validation.

## Start the worker

The security worker runs in the local Compose stack. It is not part of the GKE
deployment: no manifest in [k8s/](../k8s/) runs it, so production's Security
findings page shows only what a scan has published.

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
| [Official CVE List](https://github.com/CVEProject/cvelistV5) | Full snapshot, then new **and modified** records from `deltaLog.json`; ten-minute overlap; checkpoint advances only after all records are stored. A gap outside the rolling log triggers another snapshot. A delta log over an hour old is a source failure. |
| [OSV](https://google.github.io/osv.dev/post-v1-querybatch/) | Query exact ecosystem/package/version combinations, shared across repositories. Follow per-query pagination and fetch full records; ignore withdrawn records. |
| [GitHub advisories](https://docs.github.com/en/rest/security-advisories/global-advisories) | Query relevant package names, including reviewed, unreviewed, and malware reports; follow every page and evaluate version ranges locally. |
| [CISA KEV](https://github.com/cisagov/kev-data) | Fetch the full catalog conditionally and join CVE aliases. Use CISA's official GitHub mirror if the canonical endpoint is unavailable. |
| Configured vendor JSON feeds | Match explicit package/version or API integration identifiers and process urgent notices without requiring a CVE ID. |

Resolved inventories use **uv.lock version 1** and **package-lock.json versions
2/3**, including nested lockfiles, npm aliases/scoped packages, and transitive
dependencies. An adjacent supported lockfile takes precedence over manifests;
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
installed version; they appear in inventory issues, and no version is guessed.
Constraints narrow requirements but never introduce additional packages.
Includes cannot escape the repository, follow symlinks, or fetch remote files.

**Manifest scans always have partial coverage**, including fully pinned
requirements: they do not establish the complete transitive dependency graph.
Usable pins still produce findings and emergency events. Unknown or failed
inventory portions preserve prior findings rather than silently clearing them.
The upgrade gate remains closed until complete, resolved scans are available.

The inventory conservatively includes dev/optional packages and all declared
Python marker branches; it does not evaluate the scanner host as the deployment
environment. A finding's `package.version_basis` distinguishes a `declared`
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
types in `dashboard/src/types/security.ts`. The dashboard's **Security findings**
page (`dashboard/src/SecurityPage.tsx`) renders them.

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
