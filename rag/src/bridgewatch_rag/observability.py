"""Structured request records suitable for Cloud Logging and local stderr."""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid

from fastapi import Request

from bridgewatch_rag import config

_REQUEST_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")
_TRACE_ID = re.compile(r"^[0-9a-fA-F]{32}$")


def deployment_metadata() -> dict[str, str]:
    return {
        "source_commit": os.getenv("SOURCE_COMMIT", "unknown"),
        "corpus_version": os.getenv("CORPUS_VERSION", "unversioned"),
        "revision": os.getenv("K_REVISION", "local"),
    }


def emit_request(record: dict) -> None:
    logger = logging.getLogger("bridgewatch.request")
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)
        logger.propagate = False
        logger.setLevel(logging.INFO)
    logger.info(json.dumps(record, allow_nan=False, separators=(",", ":")))


async def log_request(request: Request, call_next):
    supplied = request.headers.get("x-request-id", "")
    request_id = supplied if _REQUEST_ID.fullmatch(supplied) else uuid.uuid4().hex
    request.state.request_id = request_id
    started = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Corpus-Version"] = deployment_metadata()["corpus_version"]
        return response
    finally:
        # Use the route template; query strings, request bodies, authorization
        # headers and user-provided repository paths never enter this record.
        route = request.scope.get("route")
        record = {
            "severity": "ERROR" if status >= 500 else "WARNING" if status >= 400 else "INFO",
            "event": "http_request",
            "request_id": request_id,
            "method": request.method,
            "route": getattr(route, "path", "unmatched"),
            "status": status,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 3),
            "model": config.EMBEDDING_MODEL,
            "retrieval_mode": config.RETRIEVAL_MODE,
            "retrieval_candidates": config.RETRIEVAL_CANDIDATES,
            "retrieval_rrf_k": config.RETRIEVAL_RRF_K,
            **deployment_metadata(),
        }
        if hasattr(request.state, "result_count"):
            record["result_count"] = request.state.result_count
        project = os.getenv("GCP_PROJECT", "")
        trace = request.headers.get("x-cloud-trace-context", "").split("/")[0]
        if project and _TRACE_ID.fullmatch(trace):
            record["logging.googleapis.com/trace"] = f"projects/{project}/traces/{trace}"
        emit_request(record)
