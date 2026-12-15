# Use BridgeWatch in a GitHub repository

> **Superseded.** This GitHub Action is BridgeWatch's earlier per-repository integration, kept for reference. Repositories now connect by installing the BridgeWatch GitHub App, and reviews open pull requests or issues ([hosted analysis](../../README.md#hosted-analysis-from-an-upstream-release-to-a-pull-request)). The Action only fetches and records upstream documents (and optionally ingests them); it does not run the agent or push edits.

The Action reads the checked-out repository's Python and npm manifests. For each covered dependency it fetches an explicitly mapped upstream document, saves the exact bytes, and records a commit-pinned URL and SHA-256. Each run publishes an Actions artifact and a summary with the number of covered dependencies. The coverage file lists every unmapped package.

**In BridgeWatch**, the checked-in [workflow](../../.github/workflows/bridgewatch.yml) calls the local action. **In another repository**, copy [consumer.yml](consumer.yml) to `.github/workflows/bridgewatch.yml` and replace `BRIDGEWATCH_COMMIT_SHA` with the full published commit containing this action. The referencing repository needs read access to that revision. The workflow runs on its default branch schedule every six hours, on manifest changes, by manual dispatch, or on a `repository_dispatch` with event type `bridgewatch-upstream-change`.

A scheduled run observes the newest upstream state. Delivering individual changes immediately requires an upstream event sender. The consumer's own release webhook only sees releases for that consumer repository. A GitHub App with installation permissions, webhook verification, delivery deduplication and a reconciliation poll is an option for the team's hosted multi-repository service. The Action needs no hosted listener. [GitHub workflow events](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows) · [GitHub Apps](https://docs.github.com/en/apps/creating-github-apps/about-creating-github-apps/about-creating-github-apps)

The default [catalog](sources.json) maps six packages. To change it, copy that JSON into the consumer repository, edit the mappings, and pass `with: {catalog: .github/bridgewatch-sources.json}` to the action. A `commits` mapping follows edits to a file on the upstream default branch. A `releases` mapping reads the file at the commit underlying GitHub's latest release. Use release tracking only for repositories where the tag identifies the package's SDK version. The job downloads public upstream documents and performs no package installs from the consumer repository.

**To refresh a RAG index**, set the action input `ingest-collection` to a dedicated collection. On that runner, configure the existing PostgreSQL/pgvector schema, Google credentials, Vertex project and document bucket as in the runbook. Set the serving instance's `SEARCH_COLLECTIONS` to include that collection and its `MONITOR_COLLECTION` for SDK-version lookup. The normal ingestion transaction handles supersession and embedding reuse. The default workflow produces evidence artifacts and leaves indexing optional. Upgrading a dependency in source code remains a separate decision.

The same refresh runs locally with Python 3.12 or later, from this checkout:

```bash
PYTHONPATH=rag/src python3 rag/scripts/watch_repo.py \
  --repo examples/openai-decisions-app --output /tmp/bridgewatch-docs
uv run --project rag --locked python rag/scripts/ingest.py \
  --dry-run --manifest /tmp/bridgewatch-docs/manifest.json --repo-id github-demo
```
