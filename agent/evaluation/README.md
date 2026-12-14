# Evaluating the Bridgewatch agent

This folder holds a small labeled benchmark for the hosted review: given a repository and an
upgrade (`package from → to`), does the agent

1. reach the right **decision**: `affected` (code must change), `not_affected`, or `blocked`
   (the upgrade shouldn't be made yet, e.g. the release is yanked or needs a newer Python);
2. open a **pull request only when code must change**, never for an unaffected repo; and
3. propose a **correct fix**: the right files, the old call gone, the new call present and, where
   the case has one, the repository's own test passing in Docker after the fix?

`bridgewatch-agent-eval` runs each case through the same review the worker runs in production
(`build_onboarding_task`, the upstream tools, `search_documentation`, `propose_edit`), using the
same rule for when a pull request opens (`changes_code`: a version bump alone opens none).

## Cases

Each case is a folder in `cases/`:

```
cases/<id>/
  case.json      what is upgraded and what the right answer is
  repo/          the repository as it is before the review (becomes a one-commit git checkout)
  reference/     affected cases only: the files as a correct fix leaves them
```

`case.json`:

| Field | Meaning |
|---|---|
| `description` | why the case is labeled the way it is (the breaking change, or why nothing breaks) |
| `package` | `integration`, `ecosystem`, `package`, `upstream` (GitHub repo), `from`, `to` |
| `expected.decision` | `affected`, `not_affected` or `blocked` |
| `expected.files` | affected only: the files a fix must touch |
| `expected.checks` | affected only: per file, strings that must be `absent` / `present` after the fix |
| `test` (optional) | `python` version and `command`; run in Docker with the `to` version installed |

The first batch has 10 cases: 4 affected (openai 0.28 → 1.0, pydantic `regex=` → `pattern=`, httpx
`proxies=` → `proxy=`, pydantic `BaseSettings` moved to `pydantic-settings`), 4 not affected
(minor upgrades and code that doesn't touch what changed), and 2 blocked (a yanked requests
release; a release that needs Python 3.10 in a repo that targets 3.8).

**Tests are protected.** Before a case's test runs, its `tests/` folder is restored from the
fixture, so an agent can't pass by editing the test. Tests run with `--network none`.

Before trusting the labels, validate them (no model, no cost):

```bash
uv run bridgewatch-agent-eval --check-cases              # each reference fix passes its checks
uv run bridgewatch-agent-eval --check-cases --run-tests  # + tests fail before the fix, pass after (Docker)
```

## Configurations

| Name | Tools |
|---|---|
| `full` | production: SDK diff (`compare_package_versions`), PyPI/npm facts (`check_package_versions`), `search_documentation`, file tools, `propose_edit` |
| `model-only` | file tools and `propose_edit` only: the model's own knowledge. The baseline the tools must beat. |

## Running it

Needs Gemini on Vertex (your Google login) and, for `full`, the deployed documentation search:

```bash
gcloud auth application-default login                    # once; the agent uses these credentials
cd agent
uv run bridgewatch-agent-eval --run-tests                # all cases, both configurations
uv run bridgewatch-agent-eval --case httpx-proxies-removed --config full   # one case
```

- Defaults: `GOOGLE_GENAI_USE_VERTEXAI=True`, project `bridgewatch-511901`, location `us`,
  `BRIDGEWATCH_RAG_URL=https://bridgewatch.dev/api`. Any of them can be overridden with the
  environment. Documentation search only works while Cloud SQL is running; otherwise, point
  `BRIDGEWATCH_RAG_URL` at the local Compose stack.
- `GITHUB_TOKEN` (optional) raises the GitHub rate limit for `compare_package_versions`.
- **Cost:** each case is one agent run per configuration (a few minutes and some Gemini calls). The
  full batch is about 20 runs; `--repeats 3` triples it.

Each run writes `results/<UTC time>/results.json` (every score, with the report) and
`summary.md` (the tables below). `results/` is git-ignored; copy a run you want to keep.

## What the summary reports

Per configuration:

- **Decision accuracy:** the verdict line (`Verdict: affected | not affected | blocked`) matches the label.
- **Fix correct:** affected cases where the review opened a PR, touched the expected files, passed
  every check and (with `--run-tests`) the test.
- **Unnecessary PRs:** PRs on cases that aren't affected. This is the most costly mistake for users.
- **Missed PRs:** affected cases without a PR.
- Mean seconds and tool calls per review, and one row per case.

## Adding a case

1. Make `cases/<id>/repo/` a small repository that uses the package at `from` (pin it in
   `requirements.txt` or `pyproject.toml`).
2. Write `case.json`. For an affected case, add `reference/` with the fixed files, the
   `checks`, and ideally a test under `repo/tests/` that **fails at `to` before the fix and passes after**.
3. Run `--check-cases --run-tests` until it reports no problems.

Prefer real breaking changes from the packages Bridgewatch watches, and keep a balance of affected,
not-affected and blocked cases, so a model that always says "affected" can't score well.
