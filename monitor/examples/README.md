# Monitor: example inputs, outputs and logs

The security display examples are synthetic format examples, not a live
vulnerability assessment:

- [`security-report.sample.txt`](security-report.sample.txt): default readable CLI report.
- [`security-report.sample.json`](security-report.sample.json): version 1 frontend response.

They show one advisory affecting the same package version in two lockfiles.
The artifacts described below are the earlier release-monitor examples.

Real artifacts from 2026-10-17, copied from the monitor's data folder (which is
gitignored) so the pipeline's behaviour can be checked without running it. All
content is public GitHub metadata; no credentials.

**Input:** [`../sources.json`](../sources.json), the watched repositories,
streams and document rules, plus GitHub's API.

| File | What it shows | Produced by |
|---|---|---|
| [`docker-run.log`](docker-run.log) | The containerized monitor end to end on a fresh volume: baseline, backfill (2,755 events), manifest (66 documents), a no-op rerun, and a bad token making the container exit 1 | `docker compose up monitor` / `run --rm monitor ...` |
| [`check.log`](check.log) | Two scheduled hourly runs: one with nothing new (all 304s), and the 21:00 UTC run that caught openai-python v3.34.0, published at 20:34 UTC | the hourly `launchd` job |
| [`events.sample.jsonl`](events.sample.jsonl) | Six change events: backfilled history (the oldest Stripe spec commit from 2017, the latest of each stream) and the live detection of v3.34.0 (`origin: "check"`, detected 26 minutes after release) | `backfill`, `check` |
| [`polls.sample.jsonl`](polls.sample.jsonl) | Poll records: first baselines (made without a token: 60/hour limit), 304s costing 0 bytes, and the 200 that found v3.34.0 | `check` |
| [`manifest.sample.json`](manifest.sample.json) | Six of the 66 entries of the first manifest, one of each kind: Stripe and GitHub specs, GitHub's changelog, one of Twilio's 60 specs, Twilio's upgrade guide, OpenAI's changelog | `manifest` |
| [`summary.csv`](summary.csv) | Per stream over the last year: updates, updates per week, median and p90 gap, and how many hourly checks would find nothing | `analysis/explore_history.py` |
| [`timeline.png`](timeline.png) | Every upstream update in the last year, one row per stream | `analysis/explore_history.py` |
| [`patterns.png`](patterns.png) | Updates by day of week and hour of day (UTC): the patterns a scheduling model could use | `analysis/explore_history.py` |

The full outputs (2,755+ events, every poll, all manifests) stay in
`monitor/data/`. To regenerate everything from scratch, follow
[`../README.md`](../README.md) (Running in Docker, or Setup and Running); the
analysis files come from
`uv run --with matplotlib python analysis/explore_history.py`.
