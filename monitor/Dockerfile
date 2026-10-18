# syntax=docker/dockerfile:1
# The upstream monitor as a container. Same layout as rag/Dockerfile.
#
#   docker compose up monitor                       -> check, then manifest, then exit
#   docker compose run --rm monitor backfill        -> any bridgewatch-monitor command
#
# GITHUB_TOKEN comes from the environment at run time (compose's env_file);
# it is never copied into the image. Data lives in the volume at /data/monitor.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    MONITOR_DATA_DIR=/data/monitor

WORKDIR /app

# Install dependencies first (cached unless the lockfile changes). --no-dev
# leaves out pytest.
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project --no-dev

# Then the monitor itself. The default (editable) install keeps the code in
# /app/src, next to /app/sources.json, which the registry finds relative to
# the package. .dockerignore keeps data/, .venv and tests out of the image.
COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev

# Run as an unprivileged user that owns the data folder. A new named volume
# mounted at /data/monitor starts with this folder's ownership.
RUN useradd --create-home app && mkdir -p /data/monitor && chown -R app /data \
    && chmod +x /app/docker-entrypoint.sh
USER app

ENTRYPOINT ["/app/docker-entrypoint.sh"]
