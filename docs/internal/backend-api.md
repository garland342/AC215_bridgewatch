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

Only the base name of the uploaded filename is used. If the archive cannot be
unpacked, the repository directory is removed and the endpoint returns 400.

Returns a JSON object containing repo_id, archive, and file_count.

The handler stops after archive extraction; the dashboard then calls
GET /repos/{repo_id}/dependencies, POST /search and the agent's POST /analyze.

## GET /repos

Lists the repositories found under REPO_STORAGE_DIR, newest first. Returns
container (the RAG container's hostname), storage_dir, and repos. Each repo
has repo_id, archive, path, uploaded_at, file_count, and total_bytes.

The dashboard uses this endpoint to show which uploads are stored in the RAG
container.

## GET /repos/{repo_id}

Returns one repository's summary plus files: the extracted files under src,
each with a relative path and size. At most 1000 files are listed; truncated
is true when more exist. Unknown or malformed IDs return 404.

## GET /repos/{repo_id}/dependencies

Extracts the repository's dependencies from requirements*.txt, pyproject.toml
(PEP 621, dependency groups, Poetry) and package.json, skipping node_modules,
virtualenvs and build output. Returns repo_id and dependencies; each has name,
ecosystem (pypi or npm), specifier, version (the pin or lower bound), pinned,
manifest, latest_version and query, the breaking-change question sent to
POST /search.

latest_version is the newest release among the documents ingested into the
monitor's collection (MONITOR_COLLECTION, default upstream-monitor; returned
as versions_from) whose metadata lists the package under packages. Versions
are compared numerically and prereleases are ignored. It is null for packages
no monitored source declares. If the database cannot be reached, the
dependencies are still returned, all without latest_version, and
versions_error says why. Unknown or malformed IDs return 404.
