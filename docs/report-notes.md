# Notes for the final report

A running list of what the write-up should cover, kept as the work happens. Numbers
are copied from the runs named next to them; re-check them against the latest DVC
metrics before they go into the report.

## Evaluation

### What is evaluated and how

- **Task.** Given a repository and an upstream upgrade (package, from version, to
  version), does the agent (1) decide correctly whether the repository is affected
  (`affected`, `not_affected`, `blocked`), and (2) when affected, propose a fix that
  works?
- **Labeled cases** in `agent/evaluation/cases/<id>/`: a small repository, `case.json`
  (the expected decision, files that must change, string checks, files that must stay
  unchanged) and, for affected cases, `reference/` with a correct fix.
- **19 cases** in three groups:
  - 10 clear single changes: 4 affected, 4 not affected, 2 blocked (a yanked release,
    a release that needs a newer Python).
  - 9 harder cases built around how agents actually fail:
    - code that is deep or indirect (a call four layers down, options hidden in a
      `**settings` dict);
    - decoys that look affected but aren't;
    - a review with two packages at once;
    - three taken from real production misses (see below).
- **Metrics** (see `evaluation.py`):
  - decision accuracy;
  - correct fixes on affected cases;
  - unnecessary PRs (a PR on a not-affected case);
  - missed PRs;
  - collateral edits (files the fix should not touch);
  - static checks passed;
  - tests passed;
  - mean time and mean tool calls per review.
- **Tests run in Docker** with `--network none`. Each case's `tests/` folder is
  restored from the fixture first, so an agent can't pass by editing the test. Case
  tests are checked to *fail before the fix and pass after* (`--check-cases
  --run-tests`).
- **Ablation.** The `full` configuration (changelog, SDK diff, registry and
  documentation-search tools) against `model-only` (no upstream tools; the model's
  own knowledge).
- **Reproducibility.** The `agent-eval` DVC stage (`dvc.yaml`, parameters in
  `params.yaml`, results in `agent/evaluation/dvc/metrics.json`). Experiments run with
  `dvc exp run -S ...` and are compared with `dvc exp show`. Results are pushed to the
  team's GCS remote with `dvc push agent-eval`.

### Results so far

- **First 10 cases, 1 run each.**
  - Decisions: full 10/10, model-only 9/10. Model-only called the yanked release
    `not_affected`. Registry facts (yanked releases, Python requirements) need the
    tools; the model can't know them.
  - Correct fixes: full 4/4, model-only 3/4.
  - Static checks: full 8/8, model-only 6/8.
  - Speed: full is slower (93 s vs 37 s mean) and uses more tools (17.0 vs 6.6 calls).
- **7 harder cases, 1 run each.**
  - Decisions: 7/7 in both configurations.
  - Tests: 6/7 in both. `pydantic-v2-layered-app` failed in both: `Optional` fields
    that become required, and a `str` field fed integer ids. Both only fail at
    runtime.
- **Experiment: Pydantic migration guide as a source** (DVC experiment, 3 repeats,
  pydantic case).
  - Tests passed went from 0/3 to 2/3 once the official migration guide was ingested.
  - All 3 runs added `coerce_numbers_to_str=True` and cited the guide.
  - The failed run missed adding `= None` to `Optional` fields.
  - The takeaway: the agent is limited by its evidence, and adding the right document
    measurably fixed a class of misses.
- **Baseline: 18 cases × 2 configurations × 3 repeats = 108 runs** (DVC `agent-eval`,
  finished 2026-12-14 06:56; `agent/evaluation/dvc/metrics.json`).

  | | full | model-only |
  |---|---|---|
  | Decision accuracy | 54/54 (100%) | 51/54 (94%) |
  | Correct fixes (affected) | 29/30 (97%) | 24/30 (80%) |
  | Unnecessary / missed PRs | 0/24, 0/30 | 0/24, 0/30 |
  | Collateral edits | 0/54 | 0/54 |
  | Static checks | 72/72 (100%) | 69/72 (96%) |
  | Tests passed | 38/39 (97%) | 33/39 (85%) |
  | Mean time / tool calls | 72 s / 18.2 | 44 s / 9.5 |

  Where they differ (each failure is consistent across repeats, not random):
  - `requests-yanked-release`: model-only said `not_affected` in 3/3 runs; full said
    `blocked` in 3/3. The model can't know a release was yanked; the registry tool can.
  - `httpx-indirect-options`: model-only failed the test in 3/3 runs (2/3 checks). It
    missed the `proxies` key hidden in a settings dict that is unpacked with `**`.
    Full passed 3/3.
  - `pydantic-v2-layered-app`: model-only failed 3/3 and full failed 1/3. These are the
    runtime-only Pydantic changes (required `Optional` fields, a `str` field fed
    ints), which the migration-guide source improved.
  - The upstream tools cost about 1.6× the time and 1.9× the tool calls, for +6 points
    of decision accuracy, +17 points of correct fixes and +12 points of tests passed.
  - Note: CD deploys replaced the api pod a few times during the run. No failure lines
    up with them (every failure repeats in all its runs), but say so in the report.
  - These numbers cover 18 cases. Case 19 (`stripe-positional-only-buried`) was added
    afterwards and needs its own run.

### Failures found in production, and what each changed

Each is a story for the report: a real miss, the cause, the fix, and a case that now
measures it.

1. **openai 3.36 → 3.68 called safe.**
   - Cause: GitHub's compare API lists at most 300 files, and the folder with the
     3.37.0 break was left out.
   - Changes: the compare tool now says when its list is incomplete; a changelog tool
     was added that reads every release note in the range; and the
     `openai-long-range-structured-instructions` case.
2. **Same review, different answer.**
   - The second "Review now" of the test repository produced no PR. Search results
     depended on the queries the model happened to write.
   - Change: the changelog tool, which returns the same sections for the same versions
     every time.
3. **Support Desk, four packages at once (2026-12-14).**
   - All decisions were right, but the PR failed 7 tests:
     - Stripe 16 made path parameters positional-only. That line was 85th of 110
       "breaking" changelog lines, behind generated enum notes. The agent fixed the
       Stripe 15 changes and stopped.
     - A Pydantic `str` field fed integers from the database. This was caught 3/3
       times in the single-package experiment, but missed with four packages
       competing for attention.
   - Changes:
     - The changelog tool ranks library changes first, then API field changes, and
       only counts generated additions. For Stripe 14→17, 110 lines became 45 and the
       break moved from position 85 to 12; 65 additions are counted, not listed.
     - The prompt asks for a per-package checklist of every breaking change
       (`path:line` or "not used") and says to check the values that reach a changed
       API (database rows, fixtures).
     - New case: `stripe-positional-only-buried`. A fix that handles only Stripe 15
       still fails its test.
   - **Re-review with these changes** (same four packages): tests 7 failed → 3 failed.
     The Pydantic `crm_id` problem was fixed (it cited the migration guide's "coerce
     numbers to strings" note). Stripe 16's positional-only change was still missed:
     the checklist the agent wrote listed only the two Stripe 15 items. The review took
     11 minutes instead of 4.5, with fewer tool calls (about 55 vs 80) but a report
     almost twice as long (392 vs about 230 lines). Writing is the slow part.
   - **Trade-off decision:** the per-item checklist was removed from the prompt (slower,
     and it didn't catch Stripe 16). The changelog ranking and the "check the values"
     line were kept. The remaining miss is the argument for running the repository's
     tests in a sandbox before opening a PR.

4. **Live test of the added-package review (Support Desk, 2026-12-14).** A push added
   `anthropic==0.125.0` (latest 2.20.0) with code that hits two breaking changes: an
   `httpx.Client` passed to `Anthropic(http_client=...)` (v1 needs `httpx2`) and
   `messages.create(temperature=...)` (removed in v1).
   - The webhook started a separate review within seconds. It opened PR #2 on
     `bridgewatch/anthropic` and left the full review's PR #1 alone.
   - Both breaks were fixed, the pin was bumped, and Support Desk's own CI passed.
     The agent kept `temperature` through `extra_body`, as the migration guide
     recommends, rather than dropping it.
   - It took 5.6 minutes, including a model retry.
   - Contrast for the report: single-package reviews pass, while the four-package review
     still misses one change.

### Limitations to state honestly

- Small cases, written by us. Real repositories are larger and messier.
- The agent is not deterministic. Single runs can mislead; the 3-repeat baseline
  measures the variance.
- Static checks are string checks and can be fooled. Tests are stronger evidence, but
  not every case has one.
- The agent reads code but never runs it. A fix can look right and still fail at
  runtime (the Pydantic misses). Running the repository's tests in a sandbox before
  opening a PR is the main next step.
- Evaluation runs depend on the deployed documentation search (Cloud SQL). Results can
  shift as the corpus changes.
- Multi-package reviews are harder than single-package ones. Only one case covers
  them; the Support Desk demo suggests more are needed.

## System (non-evaluation)

### What it does

- A GitHub App. Installing it subscribes the chosen repositories. Bridgewatch reads
  their dependency files (lock files, ranges and unpinned packages included) and
  watches 20 packages (PyPI and npm SDKs, e.g. openai, anthropic, stripe, twilio,
  pydantic, httpx).
- When a watched package releases, the agent reviews each subscribed repository and:
  - opens a pull request with the fix when the repository is affected;
  - opens an issue when it can't decide (`blocked`);
  - posts nothing when not affected. The outcome is still recorded and shown on the
    dashboard.
- **On connect:** one review of everything the repository is behind on, started
  within seconds by its own Kubernetes Job.
- **Package added:** a push that adds a watched package that is already behind gets a
  review of that package on its own branch.
- **On demand:** "Review now" on the dashboard, or a `/bridgewatch review` comment
  from a collaborator, with a 30-minute cooldown.
- **Dashboard** at https://bridgewatch.dev: repository pages, review history, each
  review's report and diff, and the supported packages.

### Architecture (GKE Autopilot)

- **Webhook** (Deployment): receives GitHub App events and keeps the subscription list
  current.
- **Pipeline** (hourly CronJob): one pod, containers in order — monitor (detect
  releases), ingest (chunk and embed docs into Cloud SQL / pgvector), worker (run the
  agent, open PRs and issues).
- **API** and **dashboard** (Deployments), behind a GKE Ingress with a Google-managed
  certificate.
- **Shared state** (subscriptions, outbox, report records) lives in a GCS bucket
  mounted with GCS FUSE. Each file has one writer; report records are one file per
  repository, so concurrent reviews can't overwrite each other.
- **Identity:** Workload Identity for Google APIs. The GitHub App mints one-hour
  installation tokens per repository; there are no personal tokens in the cluster.

### Infrastructure and delivery

- **Pulumi** (`infra/`) creates:
  - the cluster;
  - the Artifact Registry repository;
  - service accounts and Workload Identity;
  - the state bucket;
  - a budget alert;
  - CD's Workload Identity Federation.
  - Pulumi's state is kept in GCS, encrypted with a Cloud KMS key.
- **CI** (GitHub Actions):
  - tests and lint per service;
  - a Kubernetes gate (a kind cluster, release and scale scripts) that runs only on
    PRs that change its inputs.
- **CD:** after CI passes on `main`, three jobs:
  - build and push the four images (tagged with the commit);
  - roll out to GKE;
  - check the live site.
  - Authentication uses Workload Identity Federation (no stored keys).

### Safety and cost

- The agent reads repositories and never executes them. Upstream text is placed in
  delimited data blocks (a prompt-injection guard). Tool targets (upstream
  repositories) are fixed from the message, never chosen by the model.
- Bot PRs are reviewed by people; nothing merges automatically.
- Cloud SQL runs continuously (policy ALWAYS) because production search and ingestion depend on it; it is the largest fixed cost. A $50/month budget alert covers the project.

### Known gaps and future work

- Run each repository's tests in a sandbox before opening a PR.
- Move shared state from bucket files to Postgres tables (transactions instead of
  single-writer files); consider Pub/Sub instead of the outbox folder.
- After the demo, restrict the dashboard to the team (IAP) and keep `/webhook` public.
- Rename or split the `rag` service: it is the general backend.
- The CI Kubernetes gate tests the older `deploy/k8s/` manifests, not `k8s/`, which is
  what runs.
- Security findings page: not connected to App repositories yet.
