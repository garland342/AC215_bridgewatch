# syntax=docker/dockerfile:1
FROM python:3.12-slim

# git is needed later for cloning repositories by URL
RUN apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

WORKDIR /app
ARG LOCAL_MODELS=false

ARG SOURCE_COMMIT=unknown
ENV SOURCE_COMMIT=$SOURCE_COMMIT
LABEL org.opencontainers.image.revision=$SOURCE_COMMIT

# Install dependencies first (cached unless the lockfile changes)
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ "$LOCAL_MODELS" = true ]; then uv sync --locked --no-install-project --no-dev --extra local; else uv sync --locked --no-install-project --no-dev; fi

# Then install the project itself
COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    if [ "$LOCAL_MODELS" = true ]; then uv sync --locked --no-dev --extra local; else uv sync --locked --no-dev; fi

RUN useradd --create-home app && mkdir -p /data/repos /data/raw /data/models && chown -R app /data
USER app

EXPOSE 8000
CMD ["fastapi", "run", "src/bridgewatch_rag/main.py", "--host", "0.0.0.0", "--port", "8000"]

# Kubernetes release images are built with LOCAL_MODELS=true and a verified
# release corpus in the build context. Preload the exact ONNX/tokenizer bytes
# used in both the validation Job and serving pods.
ARG PRELOAD_ENCODER=false
RUN if [ "$PRELOAD_ENCODER" = true ]; then \
    FASTEMBED_CACHE_PATH=/data/models python -c 'from bridgewatch_rag.local_models import encoder; encoder()' && \
    TIKTOKEN_CACHE_DIR=/data/models/tiktoken python -c 'import tiktoken; tiktoken.get_encoding("cl100k_base")'; fi
