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
| `packages` (instead of `package`) | several upgrades reviewed together, as "Review now" does; each also has its own `decision` |
| `expected.decision` | `affected`, `not_affected` or `blocked`: the review's one verdict (with several packages: affected if any is, else blocked if any is) |
| `expected.files` | affected only: the files a fix must touch |
| `expected.checks` | affected only: per file, strings that must be `absent` / `present` after the fix |
| `expected.unchanged` | files a correct review must leave alone (decoys, an unaffected package's code). Editing one is a **collateral edit** and makes the fix incorrect |
| `test` (optional) | `python` version and `command`; run in Docker with the `to` version installed |

**19 cases.** The first 10 are single, clear breaking changes:
- 4 affected: openai 0.28 → 1.0, pydantic `regex=` → `pattern=`, httpx `proxies=` → `proxy=`, and pydantic
  `BaseSettings` moved to `pydantic-settings`.
- 4 not affected: minor upgrades, and code that doesn't touch what changed.
- 2 blocked: a yanked requests release, and a release that needs Python 3.10 in a repo that targets 3.8.

The 9 harder ones target how agents actually fail:

| Case | What makes it hard |
|---|---|
| `openai-service-v1-migration` | five breaking patterns in five modules: chat calls, streaming (`chunk["choices"][0]["delta"]`), embeddings, `openai.error` in a retry decorator, and dict access to responses in a different file from the call |
| `pydantic-v2-layered-app` | `regex=`, a bare `@root_validator`, `Optional` fields that become required, and a `str` field fed integer ids by another module. The last two only fail at runtime |
| `httpx-indirect-options` | `proxies` is a key in a settings dict unpacked with `**options`; `Client(app=)` hides in a helper module. Neither is visible at a call site |
| `openai-deep-call-chain` | the only call is four layers down, under `import openai as llm`, among 18 unrelated modules |
| `pydantic-lookalike-not-affected` | decoy: a homemade `.dict()`, a function named `validator`, a non-pydantic `class Config`. Nothing breaks |
| `httpx-requests-proxies-not-affected` | decoy: `proxies=` goes to requests, which still supports it. Nothing breaks |
| `mixed-openai-and-pydantic` | two upgrades in one review: openai breaks the code, pydantic doesn't. The fix must touch only the openai code |
| `openai-long-range-structured-instructions` | from a production review that called a breaking upgrade safe: openai 3.36.0 → 3.68.0 changes over 1,000 files, more than GitHub's compare lists in one answer (300), and the folder with the 3.37.0 break was left out. Two modules use question `instructions` as text; a prompts module (decoy) does string work on its own text |
| `stripe-positional-only-buried` | from the Support Desk demo (2026-12-14): stripe 14 → 17 crosses v15 (no longer a dict, `Decimal` fields) and v16 (path parameters positional-only). The v16 line was 85th of 110 "breaking" changelog lines, behind generated enum notes; the agent fixed v15 and stopped. A v15-only fix fails the test |

The openai and stripe cases' tests run against a small fake server started by `tests/conftest.py`, so they work
offline.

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
- `GITHUB_TOKEN`: practically required. The changelog and compare tools call GitHub's API, and a
  long version range is compared in parts (see `tools/sdk_diff.py`): without a token, GitHub allows
  60 calls an hour, not enough for one full run. Any token that can read public repositories works
  (a fine-grained token with no repository access).
- **Cost:** each case is one agent run per configuration (a minute or two and some Gemini calls). The
  full batch is 18 cases × 2 configurations = 36 runs; `--repeats 3` triples it.

Each run writes `results/<UTC time>/results.json` and `summary.md` (the tables below), or straight
into `--run-dir DIR`. Every result keeps the report, the **diff of the proposed edits** and the **end
of the test's log**, so a failure can be diagnosed without running it again. `results/` is
git-ignored; copy a run you want to keep.

## With DVC

The `agent-eval` stage in the repository's `dvc.yaml` runs the same command and tracks its result:

```bash
export GITHUB_TOKEN=...                                  # see above
uvx --from 'dvc[gs]' dvc repro agent-eval                # runs only if a dependency changed
uvx --from 'dvc[gs]' dvc metrics show                    # agent/evaluation/dvc/metrics.json
uvx --from 'dvc[gs]' dvc metrics diff main               # this branch's numbers against main's
uvx --from 'dvc[gs]' dvc exp run agent-eval -S agent_eval.cases=pydantic-v2-layered-app -S agent_eval.configs=full
```

- **Dependencies** (`deps`): the cases, the harness, the prompts (`onboarding.py`, `events.py`,
  `edits.py`), the agent, its tools and the locked dependencies. DVC hashes them; the stage reruns
  only when one changes, because a run costs 36 agent reviews. (The retrieval stage `evaluate` is
  `always_changed`; this one deliberately isn't.)
- **Parameters** (`params.yaml`, `agent_eval`): which cases (`all` or a comma list), which
  configurations, how many repeats. Changing one reruns the stage.
- **Outputs**: `agent/evaluation/dvc/run/` (results and summary, stored in the DVC remote) and
  `agent/evaluation/dvc/metrics.json` (committed to git: the numbers per configuration as fractions).
  `dvc.lock` records which file versions produced them; commit it with the metrics.

## What the summary reports

Per configuration:

- **Decision accuracy:** the verdict line (`Verdict: affected | not affected | blocked`) matches the label.
- **Fix correct:** affected cases where the review opened a PR, touched the expected files, passed
  every check and (with `--run-tests`) the test.
- **Unnecessary PRs:** PRs on cases that aren't affected. This is the most costly mistake for users.
- **Missed PRs:** affected cases without a PR.
- **Collateral edits:** reviews that edited a file the case says must stay unchanged.
- Mean seconds and tool calls per review, and one row per case.

## Adding a case

1. Make `cases/<id>/repo/` a small repository that uses the package at `from` (pin it in
   `requirements.txt` or `pyproject.toml`).
2. Write `case.json`. For an affected case, add `reference/` with the fixed files, the
   `checks`, and ideally a test under `repo/tests/` that **fails at `to` before the fix and passes after**.
3. Run `--check-cases --run-tests` until it reports no problems.

Prefer real breaking changes from the packages Bridgewatch watches, and keep a balance of affected,
not-affected and blocked cases, so a model that always says "affected" can't score well.
