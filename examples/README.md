# Examples

## `openai-decisions-app/` (illustrative)

A tiny **illustrative** application for demonstrating BridgeWatch's agent. It is
not a real product, and its use of the OpenAI SDK's Live/Decisions API is an
approximation written from the openai-python changelog, not verified against
the SDK; it exists so the agent has realistic call sites to find.

The expected findings are documented here, outside the app folder, because the
agent can read every file in its workspace and must not be told the answer.

- Pinned to `openai==3.36.1`; investigated for the openai-python **v3.42.0**
  release event ([`../contracts/examples/openai-python-release.json`](../contracts/examples/openai-python-release.json)).
- **3.37.0**, between the two, has a breaking change: Live question
  `instructions` can be a string or a list of structured parts. `app/decisions.py`
  calls `.strip()` / `.lower()` on it, so it is **affected**; the changelog's
  remedy is an `isinstance(question.instructions, str)` check.
- `app/images.py` (`client.images.generate`) is **not affected**: a control.
- 3.42.0 itself adds features only, so an agent that looks at 3.42.0 alone
  wrongly reports "not affected".

Saved agent reports, so the result can be read without rerunning Gemini:
[`openai-decisions-app-reports/baseline.md`](openai-decisions-app-reports/baseline.md)
(the first task message: wrong, recommended an upgrade across the breaking
change) and [`openai-decisions-app-reports/fixed.md`](openai-decisions-app-reports/fixed.md)
(the current task message, run in Docker: correct).

Run it with documentation search running (root README, `compose.search.yaml`).
The agent's defaults (`gemini-3.5-flash`, location `us`) now work, so the
overrides below are optional. Vertex AI may answer `429 RESOURCE_EXHAUSTED` when
shared capacity is busy; the agent retries and falls back to the configured
fallback models, and otherwise retry after a minute. The envelope command reads
the monitor's local data; on a fresh clone, pipe in the committed copy instead:
`cat ../contracts/examples/openai-python-release.json`.

Locally (the workspace is the folder itself):

```bash
cd agent
(cd ../monitor && uv run bridgewatch-monitor envelope f39c4c3b) \
  | uv run --env-file ../.env env \
      GOOGLE_CLOUD_PROJECT="$(grep '^GCP_PROJECT=' ../.env | cut -d= -f2)" \
      GOOGLE_CLOUD_LOCATION=global BRIDGEWATCH_AGENT_MODEL=gemini-3.5-flash \
      BRIDGEWATCH_RAG_URL=http://localhost:8000 \
      BRIDGEWATCH_WORKSPACE_ROOT="$PWD/../examples/openai-decisions-app" \
      bridgewatch-agent-handle-event -
```

In Docker, the way the product works: upload the app like the dashboard does,
then run the agent container on the uploaded copy:

```bash
(cd examples/openai-decisions-app && zip -qr /tmp/openai-decisions-app.zip .)
curl -F "file=@/tmp/openai-decisions-app.zip" http://localhost:8000/repos   # note the repo_id
export BRIDGEWATCH_ADC_FILE="$HOME/.config/gcloud/application_default_credentials.json"
(cd monitor && uv run bridgewatch-monitor envelope f39c4c3b) \
  | docker compose --profile agent run --rm --no-deps -T \
      -e BRIDGEWATCH_WORKSPACE_ROOT=/data/repos/<repo_id>/src \
      -e BRIDGEWATCH_AGENT_MODEL=gemini-3.5-flash -e GOOGLE_CLOUD_LOCATION=global \
      -v "$BRIDGEWATCH_ADC_FILE:/run/adc/application_default_credentials.json:ro" \
      agent bridgewatch-agent-handle-event -
```

`-T` lets the envelope be piped into the container. Add `--print-prompt` to
see the task message without calling Gemini.
