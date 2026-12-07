import atexit
import os
import socket
import subprocess
import time
from functools import lru_cache
from pathlib import Path

import numpy as np
import psycopg
from google import genai
from google.genai import types
from pgvector.psycopg import register_vector
from psycopg.rows import dict_row

from bridgewatch_rag import local_models

ROOT = Path(__file__).resolve().parents[2]

PROJECT = os.getenv("GCP_PROJECT", "")
REGION = os.getenv("GCP_REGION", "us-central1")
BUCKET = os.getenv("DOCS_BUCKET", "")

MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
DIMENSIONS = 768

TENANT = os.getenv("TENANT_ID", "local-demo")
REPO = os.getenv("REPO_ID", "bridgewatch")

# Some networks advertise IPv6 routes that cannot reach Google endpoints.
# This opt-in affects only this Python process, never the Mac's settings.
if os.getenv("BRIDGEWATCH_FORCE_IPV4", "0") == "1":
    _getaddrinfo = socket.getaddrinfo

    def _ipv4_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        if family == socket.AF_UNSPEC:
            family = socket.AF_INET
        return _getaddrinfo(host, port, family, type, proto, flags)

    socket.getaddrinfo = _ipv4_getaddrinfo

_started = time.monotonic()


def log(message):
    print(f"[{time.monotonic() - _started:6.1f}s] {message}", flush=True)


def source_commit():
    """Identify the checkout locally, or use the revision supplied to a container."""
    if commit := os.getenv("SOURCE_COMMIT"):
        return commit
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except (FileNotFoundError, subprocess.CalledProcessError) as error:
        raise RuntimeError("Set SOURCE_COMMIT when running without Git metadata.") from error


def connect():
    # Psycopg reads PGHOST, PGPORT, PGDATABASE, PGUSER, PGPASSWORD.
    connection = psycopg.connect(
        "", row_factory=dict_row, autocommit=True,
        connect_timeout=10, options="-c statement_timeout=30000",
        application_name="bridgewatch-docs",
    )
    register_vector(connection)
    return connection


@lru_cache(maxsize=1)
def embedding_client():
    client = genai.Client(
        vertexai=True,
        project=PROJECT,
        location=REGION,
        http_options=types.HttpOptions(
            timeout=30000,
            retry_options=types.HttpRetryOptions(attempts=2),
        ),
    )
    atexit.register(client.close)
    return client


def embed(text, task_type):
    if MODEL == local_models.EMBEDDER:
        encoder = local_models.encoder()
        return next(encoder.query_embed(text) if task_type == "RETRIEVAL_QUERY" else encoder.passage_embed(text))
    response = embedding_client().models.embed_content(
        model=MODEL,
        contents=text,
        config=types.EmbedContentConfig(
            task_type=task_type,
            output_dimensionality=DIMENSIONS,
            auto_truncate=False,
        ),
    )

    vector = np.asarray(
        response.embeddings[0].values,
        dtype=np.float32,
    )

    if vector.shape != (DIMENSIONS,):
        raise ValueError("Unexpected embedding dimensions")

    return vector
