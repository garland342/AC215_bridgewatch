# Contracts

Formats that one BridgeWatch component produces and another consumes. Each is
a JSON Schema plus this explanation; both sides test against the same schema
and the same examples, so neither can change the format without the other's
tests failing.

## Change event envelope, version 1

[`change_event.v1.schema.json`](change_event.v1.schema.json)

**Producer:** the upstream monitor, `bridgewatch-monitor envelope <event_id>`.
**Consumer:** the agent, `bridgewatch-agent-handle-event`.

When the monitor notices an upstream change (a new SDK release, a commit to an
API specification), the agent should investigate what it means for a
repository. The envelope is what the agent receives:

```json
{
  "contract_version": "1",
  "event":     { ...one line of the monitor's events.jsonl... },
  "documents": [ ...document versions this change produced, as evidence... ]
}
```

Real examples: [`examples/openai-python-release.json`](examples/openai-python-release.json)
(an SDK release with its CHANGELOG) and
[`examples/github-spec-commit.json`](examples/github-spec-commit.json)
(a specification commit whose evidence is an OpenAPI file).

### `event`

The change exactly as the monitor recorded it. It says *that* something
changed upstream, not that it matters to any repository; deciding that is the
consumer's job.

| Field | Meaning |
| --- | --- |
| `event_id` | SHA-256 of the stream and ref (64 hex characters). The same change always has the same id. |
| `source_id` | The watched source in `monitor/sources.json`, e.g. `openai-python`. |
| `integration` | The upstream product: `openai`, `stripe`, `github`, `twilio`. Equals each document's `provider`. |
| `source_kind` | What the repository holds: `openapi_spec`, `sdk_source`. |
| `repository` | The **upstream** GitHub repository that changed, as `owner/name` (e.g. `openai/openai-python`), from `monitor/sources.json`. Not the repository the agent investigates; that one is the agent's workspace. |
| `stream` | `commits` (a commit touched the watched path) or `releases` (a release was published). |
| `path` | The watched path for `commits`; `null` for `releases`. |
| `ref` | Commit SHA for `commits`; release tag such as `v3.42.0` for `releases`. |
| `title` | First line of the commit message, or the release name. |
| `occurred_at` | When it happened upstream (commit date or release publish date), UTC. |
| `detected_at` | When the monitor recorded it, UTC. |
| `url` | The commit or release page. |
| `prerelease` | `true`/`false` for `releases`; `null` for `commits`. |
| `origin` | Always `check` in an envelope (noticed live). |

### `documents`

Each entry is one document version the change produced, pinned to an upstream
commit (a subset of the monitor's manifest entry): `document_key`
(`repository:path`, the same for every version of a file), `title`,
`provider`, `format` (`markdown`, `openapi_json`), `path`, `source_uri` (a raw
URL pinned to `commit_sha`, the thing to cite), `commit_sha`, `committed_at`,
`sdk_version` (e.g. `3.42.0`, releases only) and `api_version` (always `null`
for now). The list can be empty, e.g. for a watch-only stream.

Only formats the RAG service can chunk are searchable through
`search_documentation`; today that is `markdown`. An `openapi_json` document is
still valid evidence to cite, but its content is not in the search index.

### Guarantees

- **Stable identity.** `event_id` never changes for a given change, so a
  consumer receiving an envelope twice can recognise the duplicate.
- **Immutable events.** The monitor never edits a recorded event.
- **Live changes only.** The producer refuses backfilled history
  (`origin: backfill`): reconstructed history is for research and never
  starts agent work.
- **Pinned evidence.** Every `source_uri` returns exactly the version
  described, forever.

### Versioning

- Consumers **ignore properties they don't know**. Adding an optional property
  is therefore allowed within version 1; add it to the schema, the examples and
  this file in the same change.
- Renaming, removing or changing the meaning or type of a property needs
  **version 2**: a new schema file and a new `contract_version`. A consumer
  must reject a `contract_version` it does not support rather than guess.
- The monitor's tests fail if `ChangeEvent` or the evidence fields drift from
  the schema, so the contract changes together with the code.

### Delivery

The envelope is the payload in every delivery mechanism; consumers never read
the monitor's files directly.

- **GitHub `repository_dispatch`** (automatic): `bridgewatch-monitor notify`
  sends each new live change to the repositories in the monitor's subscriber list (`monitor/data/subscribers.json`)
  with event type `bridgewatch-upstream-change` and the envelope as
  `client_payload`. A workflow reads it as `github.event.client_payload` (see
  [`.github/workflows/bridgewatch.yml`](../.github/workflows/bridgewatch.yml)).
  The envelope's three top-level properties fit GitHub's limit of ten.
- **An outbox message** (hosted analysis): for subscribers with
  `"delivery": "hosted"`, `notify` writes `{"repository": "owner/name",
  "envelope": ...}` to `monitor/data/outbox/`, which BridgeWatch's worker
  (`bridgewatch-agent-analyze`) consumes.
- **A pipe** (by hand):

  ```bash
  bridgewatch-monitor envelope <event_id> | bridgewatch-agent-handle-event -
  ```

Later, a queue (e.g. Pub/Sub) can carry the same payload. Whatever the
transport, a consumer may receive an envelope twice and should recognise the
repeat by `event_id`.

### Not part of this contract (yet)

Which repositories an event affects. That needs each repository's
dependencies (`requirements.txt`, `pyproject.toml`) and a mapping from
integration to Python package (`openai` → `openai`; a Twilio *specification*
release is not a `twilio` package release). Until then, whoever runs the agent
chooses the repository workspace.
