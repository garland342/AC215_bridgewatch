# syntax=docker/dockerfile:1
# On-demand BridgeWatch agent image. Credentials and the target repository are
# provided at runtime; neither is copied into the image.
FROM node:22-bookworm-slim AS node
FROM python:3.12-slim
# Security drafts resolve only registry dependencies in a private scratch directory.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm

# git: the hosted worker (bridgewatch-agent-analyze) shallow-clones each
# subscribed repository before analyzing it. The slim base image has no git.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    GOOGLE_APPLICATION_CREDENTIALS=/run/adc/application_default_credentials.json

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project --no-dev

COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev

RUN useradd --create-home app \
    && mkdir -p /run/adc /data/repos \
    && chown -R app /run/adc /data \
    && chmod +x /app/docker-entrypoint.sh
USER app

ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["bridgewatch-agent-smoke"]
