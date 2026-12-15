"""Read subscribed GitHub repositories for the independent advisory worker."""

import json
import logging
import tempfile
from dataclasses import asdict
from pathlib import Path

from bridgewatch_monitor.github import GitHubClient, GitHubError, RateLimitExceeded
from bridgewatch_monitor.github_app import GitHubApp
from bridgewatch_monitor.notify import load_subscribers
from bridgewatch_monitor.registry import load_sources
from bridgewatch_monitor.security.enrich import enrich
from bridgewatch_monitor.security.inventory import (
    MAX_LOCK_BYTES,
    SKIP_DIRS,
    Dependency,
    InventoryResult,
    SecurityError,
    read_inventory,
)
from bridgewatch_monitor.security.sbom import is_bom
from bridgewatch_monitor.security.store import SecurityStore, digest

logger = logging.getLogger(__name__)
MANIFESTS = {"uv.lock", "pyproject.toml", "package.json", "package-lock.json",
             "yarn.lock", "pnpm-lock.yaml", "poetry.lock", "Pipfile.lock"}


def _inventory(client: GitHubClient, repository: str, store: SecurityStore) -> InventoryResult:
    commit = client.resolve_commit_sha(repository, "HEAD")
    key = f"github-inventory:v6:{repository}"
    cached = store.get(key, {})

    def reuse():
        raw = cached["inventory"]
        for field in ("dependencies", "declarations"):
            raw[field] = [Dependency(**dep) for dep in raw[field]]
        return enrich(client, repository, InventoryResult(**raw, commit=commit), store, cached["inputs"])

    if cached and store.get("inventory-head:" + repository) == [commit, cached["inputs"]]:
        return reuse()

    blobs = {}
    for item in client.commit_files(repository, commit):
        path = Path(item["path"])
        if path.is_absolute() or ".." in path.parts or not path.name:
            raise SecurityError("Invalid tree path")
        if not SKIP_DIRS.intersection(path.parts[:-1]):
            blobs[path] = item

    roots = {p for p in blobs if p.name in MANIFESTS or is_bom(p.name) or p.match("requirements*.txt")}
    configs = {parent / ".npmrc" for p in roots if p.name == "package.json" for parent in p.parents}

    def fingerprint(includes):
        # Track missing includes too, so adding a previously unresolved file invalidates the cache.
        paths = roots | configs | {Path(name) for name in includes}
        return digest([(str(p), blobs[p]["sha"], blobs[p]["mode"]) if p in blobs else (str(p),)
                       for p in sorted(paths)])

    if cached and fingerprint(cached["includes"]) == cached["inputs"]:
        store.put("inventory-head:" + repository, [commit, cached["inputs"]])
        return reuse()

    includes = set()
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        remaining = 100 * 1024 * 1024
        count = 0

        def fetch(path: Path) -> None:
            nonlocal remaining, count
            includes.add(str(path))
            item = blobs.get(path)
            if not item or item["mode"] not in ("100644", "100755"):
                raise SecurityError("Missing or non-regular dependency file")
            if count >= 500 or not 0 <= item["size"] <= min(MAX_LOCK_BYTES, remaining):
                raise SecurityError("Dependency inventory exceeds limits")
            content = client.blob(repository, item["sha"])
            if len(content) != item["size"]:
                raise SecurityError("Incomplete dependency file")
            remaining -= len(content)
            count += 1
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

        for path in blobs:
            if path in roots:
                fetch(path)
                if path.name == "package.json":
                    # The parser checks for source overrides by presence. Never
                    # download registry credentials from an npm configuration.
                    for parent in path.parents:
                        config = parent / ".npmrc"
                        if config in blobs:
                            (root / config).touch()
        # Fetch local -r and -c includes on demand, even with nonstandard filenames.
        result = read_inventory(root, repository, load_include=fetch)
        # Locks list transitive packages too. Read adjacent declarations separately
        # without changing which versions are used for advisory matching.
        from bridgewatch_monitor.security.manifests import ManifestReader
        reader = ManifestReader(root, repository)
        for path in sorted(roots):
            if path.name == "pyproject.toml":
                reader.pyproject(root / path)
            elif path.name == "package.json":
                reader.package_json(root / path)
        result.direct = [dep.to_dict() for dep in sorted(reader.dependencies)]
    inputs = fingerprint(includes)
    raw = asdict(result)
    raw.pop("commit")
    store.put(key, {"inputs": inputs, "includes": sorted(includes - {str(p) for p in roots}), "inventory": raw})
    store.put("inventory-head:" + repository, [commit, inputs])
    result.commit = commit
    return enrich(client, repository, result, store, inputs)


def _repository_client(app, name, installation):
    if installation:
        try:
            return app.client_for(installation, name)
        except GitHubError as error:
            if error.status not in (404, 422):
                raise
            # A reinstallation may have changed the ID since subscription.
            current = app.installation_for(name)
            if current == installation:
                raise
            return app.client_for(current, name)
    return app.client_for(app.installation_for(name), name)


def _read_error(error, stage):
    # Use only fixed messages. GitHub exceptions can contain sensitive response text.
    if isinstance(error, RateLimitExceeded):
        return "GitHub temporarily limited requests. The worker will retry automatically."
    if isinstance(error, GitHubError):
        if error.status == 401:
            return "GitHub rejected the App credentials. Ask the Bridgewatch operator to check the App configuration."
        if error.status == 404 and stage == "access":
            return "GitHub could not find an accessible App installation. Check the repository name and select it in the Bridgewatch GitHub App settings."
        if error.status in (403, 422):
            return "GitHub denied repository access. Check the Bridgewatch App’s repository selection and Contents read permission."
        if error.status in (404, 409):
            return "GitHub could not return the requested files. Check the default branch and the App’s access to this repository."
        if error.status == 200:
            return "GitHub returned incomplete repository data. The worker will retry automatically."
    if isinstance(error, SecurityError):
        if str(error) == "Dependency inventory exceeds limits":
            return "Dependency files exceed the scan limits of 500 files, 20 MiB per file or 100 MiB total."
        return "The repository contains an unreadable dependency file or an unsupported file path."
    return "The worker could not finish reading this repository. It will retry on the next scan."


def connected_inventories(path: Path, store: SecurityStore) -> dict[str, InventoryResult]:
    subscribers = load_subscribers(load_sources(), path)
    results = {}
    with GitHubApp.from_env(contents_read_only=True) as app:
        for subscriber in subscribers:
            name = subscriber.repository
            stage = "access"
            try:
                with _repository_client(app, name, subscriber.installation_id) as client:
                    stage = "files"
                    results[name] = _inventory(client, name, store)
                    if subscriber.delivery == "hosted":
                        results[name].integrations = list(subscriber.integrations)
            except (GitHubError, OSError, ValueError, KeyError, TypeError) as error:
                # An inaccessible repository must not clear previous findings or
                # prevent the rest from being checked. Keep GitHub errors private.
                logger.warning("Inventory failure for %s during %s (%s, status=%s)",
                               name, stage, type(error).__name__, getattr(error, "status", None))
                results[name] = InventoryResult([], [], [{
                    "file": "GitHub", "reason": _read_error(error, stage),
                }])
    return results


def display_snapshot(store: SecurityStore) -> dict:
    """Only publish active display records. SQLite and its locks stay on local disk."""
    report = store.get("security_report")
    active = set(report["active_repo_ids"])
    report["repositories"] = [r for r in report["repositories"] if r["repo_id"] in active]
    # Full inventories and unresolved package names stay in the worker.
    for row in report["repositories"]:
        inventory = row["inventory"]
        inventory.pop("files", None)
        inventory["issues"] = [{"file": issue["file"], "reason": issue["reason"]}
                               for issue in inventory.get("issues", [])]
    # Feed exceptions can contain request URLs. Keep diagnostic details in the worker.
    for feed in report["feeds"]:
        if feed["error"]:
            feed["error"] = "Feed unavailable"
    for group in [report, *report["repositories"]]:
        for error in group["errors"]:
            if error["source"] != "inventory":
                error["error"] = "Check failed. See worker logs."
    return report


def publish_snapshot(store: SecurityStore, path: Path) -> None:
    report = display_snapshot(store)
    output = tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False)
    temp = Path(output.name)
    try:
        with output:
            json.dump(report, output)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
