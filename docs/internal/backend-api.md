# Bridgewatch backend API

Source: rag/src/bridgewatch_rag/main.py

## GET /health

Returns a JSON object containing status "ok" and service "rag".

The dashboard uses this endpoint to check backend connectivity.

## POST /repos

Accepts a multipart file field named file.

The handler generates a UUID repository ID, creates a directory under
REPO_STORAGE_DIR, saves the uploaded archive, and extracts it into a
src subdirectory.

Returns a JSON object containing repo_id.

The current handler stops after archive extraction.
Dependency extraction, retrieval, and upgrade analysis are TODOs.