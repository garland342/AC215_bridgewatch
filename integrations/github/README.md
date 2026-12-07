# Automatic repository maintenance on GitHub

Install [consumer.yml](consumer.yml) as `.github/workflows/bridgewatch.yml` on the target repository's default branch. Replace `BRIDGEWATCH_COMMIT_SHA` with the full published BridgeWatch commit containing this action. This project already includes the [local workflow](../../.github/workflows/bridgewatch.yml).

Configure the target repository under **Settings → Secrets and variables → Actions**:

| Setting | Purpose |
| --- | --- |
| Secret `BRIDGEWATCH_GEMINI_API_KEY` | Gemini Developer API key used by the BridgeWatch agent. The model receives documentation and the repository files it inspects. |
| Variable `BRIDGEWATCH_AGENT_MODEL` | Optional Gemini model override. Select a model available to your key. |
| Variable `BRIDGEWATCH_TEST_IMAGE` | Linux container image containing the runtime for the repository's tests, for example `python:3.12`. |
| Variable `BRIDGEWATCH_TEST_COMMAND` | The repository's install and test command, for example `pip install -r requirements.txt pytest && python -m pytest`. The command runs in the staged checkout with the image's shell. |

Enable Actions and allow the workflow token to push to the default branch under the repository's branch rules. For an initial review, choose **Actions → BridgeWatch live maintenance → Run workflow**. The job discovers supported dependencies, fetches the mapped upstream files, and gives the agent the current documents and a checkout to inspect. It can apply exact replacements to existing tracked text files. It stages an evidence checkpoint in `.bridgewatch-reviewed.json` and pushes one commit containing the checkpoint and any validated edits. A keep decision advances only the checkpoint. An identical document and SDK version skip the model entirely.

GitHub schedules reconciliation every five minutes and may delay queued runs. A sender with access to the consumer repository can trigger reconciliation immediately with a `repository_dispatch` event of type `bridgewatch-upstream-change`. The action always fetches the upstream evidence itself. Multiple updates between polls are reviewed together at the newest observed revision. The `bridgewatch-docs` artifact includes document bytes, pinned URLs and a coverage report listing unmapped packages.

A blocked review, ambiguous replacement, failing test, or rejected push fails the run. The next run retries from the default branch's last committed checkpoint. The push uses normal fast-forward checks. View the failed step in the Actions run to diagnose credentials, tests or branch permissions.

The default [catalog](sources.json) maps six packages. To change it, copy that JSON into the consumer repository, edit the mappings, and pass `with: {catalog: .github/bridgewatch-sources.json}` to the action. A `commits` mapping follows edits to a file on the upstream default branch. A `releases` mapping reads the file at the commit underlying GitHub's latest release. Use release tracking only for repositories where the tag identifies the package's SDK version. The job downloads public upstream documents and performs no package installs from the consumer repository.

**To refresh a RAG index**, set the action input `ingest-collection` to a dedicated collection. On that runner, configure the existing PostgreSQL/pgvector schema, Google credentials, Vertex project and document bucket as in the runbook. Set the serving instance's `SEARCH_COLLECTIONS` to include that collection and its `MONITOR_COLLECTION` for SDK-version lookup. The normal ingestion transaction handles supersession and embedding reuse. The default workflow produces evidence artifacts and leaves indexing optional. The supplied consumer workflow enables live edits with the `live` input.

The same refresh runs locally with Python 3.12 or later, from this checkout:

```bash
PYTHONPATH=rag/src python3 rag/scripts/watch_repo.py \
  --repo examples/openai-decisions-app --output /tmp/bridgewatch-docs
uv run --project rag --locked python rag/scripts/ingest.py \
  --dry-run --manifest /tmp/bridgewatch-docs/manifest.json --repo-id github-demo
```

### Event delivery and pull requests

For an upstream repository you administer, install [upstream.yml](upstream.yml) in its workflows directory, adjust the documentation paths, set `BRIDGEWATCH_CONSUMER` to the consumer's owner/repository, and configure `BRIDGEWATCH_DISPATCH_TOKEN` with contents write access to that consumer. For third-party upstreams the consumer's scheduled reconciliation supplies delivery.

Set the consumer Actions variable `BRIDGEWATCH_PULL_REQUEST=true` and enable GitHub Actions pull request creation to publish tested migrations as PRs. Reserve the branch `bridgewatch/maintenance` for the workflow. While its PR is open, subsequent polls defer agent reviews until the PR closes. Keep decisions still commit their checkpoint directly to the default branch.
