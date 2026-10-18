# Milestone 2: RAG contribution

## Implemented scope

One selected API corpus (Stripe customer creation and API versioning) and two
internal Bridgewatch documents. The initial corpus contains four current
documents and eighteen chunks. This is an initial RAG-ready retrieval workflow,
not a completed migration agent or a comprehensive API-documentation corpus.

## Architecture and reproduction

See [WORKFLOW.md](WORKFLOW.md) for the file/function flow and [README.md](README.md)
for exact prerequisites and commands. From the repository root:

```bash
SOURCE_COMMIT="$(git rev-parse HEAD)" \
docker compose -f compose.rag.yaml up --build \
  --abort-on-container-exit --exit-code-from rag-pipeline
```

The RAG job runs initialization, ingestion, cached ingestion, two retrieval
examples, and verification. The proxy is a separate local container. Cloud SQL,
Cloud Storage, and Vertex AI are existing cloud services. A local VM is not
created by this command; Docker Desktop supplies the local container runtime.

Credentials: root `.env` supplies configuration/PostgreSQL credentials. ADC is
mounted read-only at runtime. Neither credentials nor local environments are
copied into the image. The proxy is accessible only inside the Compose network.

## Milestone evidence map

| Criterion | Evidence |
| --- | --- |
| Reproducible environment | `pyproject.toml`, `uv.lock`, locked image installation |
| Containerized ingestion/chunking/vectorization/retrieval | `Dockerfile.pipeline`, `compose.rag.yaml` |
| One-command start-to-finish pipeline | Command above; successful sample `run.json` |
| Data/model/code version tracking | Document hashes/snapshots plus `run.json` |
| Complete query-to-context example | Sample external/internal retrieval logs |
| Robustness checks | `tests/` and the live `verify.py` stage |
| Initial experiments and rationale | [EXPERIMENTS.md](EXPERIMENTS.md) |

The pretrained embedding model is used at inference time. This LLM-track
milestone doesn't involve training a new foundation model.

## Data and code versions

Each report identifies the Git revision and actual source fingerprint, locked
package versions, embedding model/dimensions, chunker version, source-manifest
hash, and document IDs with GCS URIs/content hashes. Current online docs are
not claimed to describe an explicit historical API version; unknown API/SDK
versions remain null. Old snapshots remain stored but leave normal search.

## Example

Input: "Where are uploaded repositories stored?" with `--source internal`.
Expected evidence: the architecture document's Repository storage section,
including `/data/repos` and the `repo-data` volume. The sample log contains the
actual query output, source, and distance. Another log demonstrates retrieval
from the official Stripe customer-creation documentation.

## Submission tasks outside this code change

- Capture a screenshot of this RAG job running, for example Docker Desktop's
  `bridgewatch-rag-m2` containers while the command is executing. Don't expose
  `.env`, passwords, or credential file contents.
- The team supplies the UI/backend screenshot, mock-up/wireframe, and slides.
- Coordinate the `milestone2` branch and final full commit hash with the team.

These screenshots/presentation/submission steps are not represented as done by
the pipeline logs. The logs are actual execution evidence, not screenshots.

## Current limits and next steps

Markdown-only collection; OpenAPI/HTML/PDF adapters are not implemented.
Retrieval uses exact cosine search; lexical indexing exists but hybrid ranking
and HNSW don't. Upstream monitoring manifests can be ingested separately with
their own repo scope. Search currently reads one scope. API endpoint wiring,
generation, upgrade impact analysis, security assessment, protected execution
tests, and GitHub PR generation belong to later work.
