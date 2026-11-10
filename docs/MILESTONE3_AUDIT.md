# Milestone 3 readiness audit

This is the pre-implementation baseline. See [MILESTONE3.md](MILESTONE3.md)
for the implementation and execution runbook added afterward.

Audited November 9, 2026, against the [AC215 Milestone 3 rubric](https://harvard-iacs.github.io/2026-AC215/milestone3/).
Baseline checkout: `b32d6d2403ae316b30cc3bdaff90d0105469e674`, branch `vertex-ai`.

**Assessment: substantial local functionality, but not yet submission-ready.**
The team confirmed during this audit that its TF has approved tracked RAG
evaluation in place of model training/fine-tuning. The remaining ML work should
follow that approved scope. Training another model and adding multi-GPU support
are unnecessary for this path. Record the agreed interpretation in the submission
README so the evaluation evidence is easy to map to the rubric.

This audit distinguishes source implementation, historical execution evidence,
and verification performed today. It does not establish the current state of
cloud resources that could not be inspected.

## Requirement coverage

| Requirement | Current status | Existing evidence | Work needed |
| --- | --- | --- | --- |
| Experiment tracking, using the approved RAG equivalent | Partial foundation | `rag/scripts/pipeline.py` records code/data/model/package fingerprints, timings and stage outcomes in `run.json`. | Add repeatable quality evaluation, log its parameters/metrics/artifacts to W&B or an equivalent tracker, and capture a successful tracked run. |
| Serverless execution of the approved evaluation workflow | Not evidenced | Vertex AI currently supplies pretrained embeddings and Gemini inference; the batch driver runs in local Docker. | Execute the approved evaluation on managed compute, preserve the job/run ID and reproducible configuration, and document submission. |
| Cloud Run / Functions deployment | Not evidenced in the repository; live status unverified | Reusable API Dockerfile, local Compose stack, Cloud SQL/Storage/Vertex integration. | Deploy an inference API, verify teaching-staff access, and commit configuration, service URL, and redeployment instructions. |
| Automated ML workflow | Implemented locally; managed execution not evidenced | `rag/scripts/pipeline.py`: initialize → ingest → cached ingest → retrieve → verify. `monitor/scripts/run-pipeline.sh`: check → manifest → ingest with retry ledger. | Run a managed preprocess/ingest → evaluate workflow, preferably Vertex AI Pipelines, and save its successful execution evidence. |
| Production monitoring | Partial | API logs database/embedding errors; monitor records upstream poll outcomes and durations; local scheduled-job logs are documented. | Verify deployed API/container logs in Cloud Logging and document how to access them and what they show. Request latency/error fields are useful additions. |
| Functional model API | Implemented and tested locally for retrieval | FastAPI `/search` uses Vertex embeddings and hybrid pgvector/keyword ranking, returns passages and citations. Upload/list/detail endpoints also exist. | Demonstrate a successful remote inference request. An agent `/analyze` endpoint would expose generated reports if that is part of the submitted scope. |
| README and code organization | Good local setup documentation; M3 details incomplete | Root and component READMEs, lockfiles, Dockerfiles, API examples and tests. | Add explicit M2→M3 changes, approved scope, evaluation tracking, managed workflow, deployment, logs, and evidence links; correct stale claims. |
| Required screenshots | Missing from inspected files | Real historical execution logs exist; `docs/mockup/*.png` are explicitly M2 wireframes. | Capture the tracked evaluation and deployed inference response. Also save pipeline/log screenshots to support the demonstration. |
| Branch, commit and presentation | Incomplete / not verified | Current checkout is `vertex-ai`; no `milestone3` branch among locally known refs, and no slides found in inspected files. | Prepare/push `milestone3`, verify its contents, prepare the 15-minute presentation, and submit its full commit hash. |

## What is already built

- **RAG ingestion and retrieval:** document fetching, Markdown chunking,
  pretrained Vertex embeddings, cache reuse, GCS snapshots, Cloud SQL pgvector,
  version/provenance tracking and hybrid search. See
  [`rag/README.md`](../rag/README.md),
  [`retrieval.py`](../rag/src/bridgewatch_rag/retrieval.py), and
  [`pipeline.py`](../rag/scripts/pipeline.py).
- **HTTP API:** `/health`, `POST /repos`, `GET /repos`,
  `GET /repos/{repo_id}`, and `POST /search`, including validation and failure
  handling. See [`main.py`](../rag/src/bridgewatch_rag/main.py).
- **Agent integration in code:** Gemini/ADK has repository inspection tools and
  a `search_documentation` HTTP tool. Change-event handling can produce an
  investigation report through a CLI. See
  [`agent.py`](../agent/src/bridgewatch_agent/agent.py) and
  [`handle_event.py`](../agent/src/bridgewatch_agent/handle_event.py).
  A current live combined agent/retrieval run was not verified in this audit.
- **Upstream monitor:** change detection, historical backfill, event envelope
  contract, ingestion manifests, and a local automated ingestion loop. This
  watches upstream dependencies; it does not by itself satisfy monitoring of a
  deployed inference service.
- **Dashboard and local containers:** upload/list/inspect UI, nginx API proxy,
  shared local repository storage, and documented Compose commands.

The upload handler still stops after extraction. It does not automatically run
dependency extraction or agent analysis (`main.py`, line 47). The agent can use
RAG through its tool, but the browser does not yet expose its investigation flow.
Full automatic code repair, execution of uploaded tests, GitHub PR generation,
and every planned dashboard screen are outside the minimum M3 checklist.

## Verification and its limits

Existing Python suites were run with `uv run --locked pytest -q` in each
component directory:

| Component | Result |
| --- | --- |
| `rag/` | 51 passed, 6 live tests skipped |
| `agent/` | 45 passed |
| `monitor/` | 196 passed |
| Total | **292 passed, 6 skipped** |

Dashboard `npm ci`, `npm run build`, and `npm run lint` passed with the already
installed nvm Node v24.15.0. The default Homebrew Node failed before npm startup
because a linked `llhttp` library was missing. A working local invocation is:

```bash
cd dashboard
export PATH="$HOME/.nvm/versions/node/v24.15.0/bin:$PATH"
npm ci
npm run build
npm run lint
```

Most current verification is offline. API unit tests replace database and
embedding dependencies; passing them does not prove current cloud connectivity.
The six skipped tests require configured live services. With a working Cloud SQL
proxy and credentials, their existing command from `rag/` is:

```bash
uv run --locked --env-file ../.env pytest -q --live
```

This command was **not** run during the audit. It includes real embedding
requests and temporary database checks.

[`rag/artifacts/sample/run.json`](../rag/artifacts/sample/run.json) records a
successful October 18 UTC local-container run against cloud services: six
successful stages, four documents, and 25.439 seconds excluding build. Its
ingestion stages reused 18 cached vectors. It is useful historical evidence,
but does not demonstrate a current deployment or tracked benchmark. The four
fixed retrieval cases in `verify.py` are smoke checks, as
[`EXPERIMENTS.md`](../rag/EXPERIMENTS.md) explicitly explains.

Live inspection was limited by two host/account issues:

- `docker compose ps --all` failed because Docker Desktop could not start.
- `gcloud run services list --project=bridgewatch-511901` could not refresh
  credentials without reauthentication.

These results do not establish that no deployed service exists. They establish
that neither its existence nor functionality could be confirmed in this audit.

## Prioritized completion plan

The following is a proposed implementation plan, not completed work. The team
can split evaluation, deployment, and documentation into parallel workstreams.

1. **Create a tracked, reproducible RAG evaluation.** Version a small labeled
   query set with expected documents/passages, pinned corpus snapshots, and a
   separate held-out portion. As a practical starting target, use 20–30 useful
   queries; this count is a recommendation, not a rubric requirement. Evaluate
   the actual hybrid retrieval used by `/search`, report recall@k, reciprocal
   rank, failures, and latency. A vector-only comparison is useful but optional.
   Log query/corpus hashes, code revision, embedding model, chunking/ranking
   parameters, per-query outputs, and aggregate metrics to one tracker. Preserve
   at least one successful run and its screenshot. Suggested files:
   `rag/evaluation/queries.jsonl` and `rag/scripts/evaluate.py`.

2. **Run the workflow on managed infrastructure.** Reuse ingestion logic in a
   Vertex AI pipeline with explicit preprocess/ingest → evaluate dependencies.
   Save run artifacts in GCS and record the experiment run ID. Commit the
   pipeline definition, dependencies, job identity/configuration, and exact
   compile/submit commands. Verify one complete successful managed run. A job
   wrapper that still requires the presenter's Mac or localhost SQL proxy is
   not sufficient evidence of managed execution.

3. **Deploy the inference API and test it remotely.** The shortest retrieval
   demonstration is the existing `/search` route backed by real Vertex and
   Cloud SQL calls. Configure a runtime service identity, database connectivity,
   secrets/configuration, and staff access; save a versioned deployment config
   and exact redeploy commands. The current API listens on port 8000, so either
   configure Cloud Run for that port or change the container to honor its
   assigned port. If the submitted demo includes upload → agent analysis across
   requests/services, replace the shared local Compose-volume assumption with
   durable storage. A `/analyze` endpoint returning a generated report and
   citations is a useful integration addition, but should not displace the
   required deployed inference demonstration.

4. **Complete production logging.** Confirm deployed request, container, and
   application error logs are visible. Document the service/project/log query
   and staff access. A structured request event with route, status, elapsed
   time, request ID and model is helpful. A custom dashboard or alerting system
   is optional: the rubric's minimum is working logging plus access instructions.

5. **Package the submission and evidence.** Add a root README M3 section with
   the approved RAG interpretation, changes since M2, evaluation reproduction,
   pipeline submission, deployment/redeployment, API examples, logging access,
   and evidence links. Put genuine screenshots and relevant run metadata in
   `docs/evidence/milestone3/`. Prepare slides covering architecture, evaluation
   results, deployment, monitoring, tests, tradeoffs and remaining scope.
   Push the final submission to `milestone3` and submit its full commit hash by
   **November 12, 2026, 10:00 PM Eastern**.

For the available calendar window: target evaluation/tracking and deployment
configuration on November 10; successful managed workflow and remote API runs
on November 11; documentation, screenshots, rehearsal and submission on
November 12. Work can begin immediately; these are suggested milestones.

## Documentation corrections to include

- `rag/README.md`, current limitations: says hybrid ranking and FastAPI search
  are absent, although both are implemented. Preserve `rag/MILESTONE2.md` as a
  historical record or clearly label its older limitations.
- Root README component table and `docs/internal/backend-api.md`: omit
  `/search` from the endpoint inventory.
- Preexisting untracked `docs/DEMO.md`: describes a demo in which inspection
  and retrieval run separately. That can remain a valid demo script, but its
  claims about agent capabilities should acknowledge the implemented RAG tool.
  Make paths portable and refresh it against the final submission.
- Local branch tracking showed `vertex-ai` 26 commits ahead of
  `origin/vertex-ai`. Remote refs were not refreshed, so this is not proof of
  what is currently pushed. Verify the final remote branch and commit explicitly.

## Completion checklist

- [ ] README records the TF-approved RAG evaluation substitution.
- [ ] One successful tracked evaluation has reproducible inputs, metrics,
      artifacts, a run link/ID and screenshot.
- [ ] One successful managed ML workflow has committed configuration,
      reproduction instructions, and saved execution evidence.
- [ ] A deployed inference endpoint responds successfully for teaching staff;
      its example calls exercise `/search` or `/analyze`, beyond `/health`.
- [ ] Deployment and redeployment are documented from a clean checkout.
- [ ] Production logs work and their access instructions are verified.
- [ ] Current local checks pass and live cloud integration is verified.
- [ ] README highlights changes since M2 and links actual M3 screenshots.
- [ ] Team has slides and has rehearsed the 15-minute demo and individual Q&A.
- [ ] Final `milestone3` branch is pushed and its full commit hash submitted.

## Technical references for the proposed path

Vertex Experiments can track run parameters, metrics and artifacts, making it
an available alternative to introducing a separate tracking service. See
[Google's experiment tracking documentation](https://cloud.google.com/vertex-ai/docs/experiments/intro-vertex-ai-experiments).

Vertex AI Pipelines supports containerized tasks with input/output dependencies;
the managed workflow proposal follows that model. See
[Google's pipeline documentation](https://cloud.google.com/vertex-ai/docs/pipelines/introduction).

Cloud Run's container contract explains listening ports and its ephemeral
filesystem; a local Compose volume does not transfer into a Cloud Run service.
See [the container contract](https://cloud.google.com/run/docs/container-contract).
Cloud Run automatically sends request logs and supported container output to
Cloud Logging. See [logging and viewing logs](https://cloud.google.com/run/docs/logging).
