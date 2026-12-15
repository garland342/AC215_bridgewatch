"""Optional evidence for the hosted worker. A supplemental failure never discards static evidence."""

import json
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

import httpx

from bridgewatch_monitor.github import GitHubError
from bridgewatch_monitor.security.inventory import Dependency
from bridgewatch_monitor.security.locks import valid_package
from bridgewatch_monitor.security.sbom import cyclonedx
from bridgewatch_monitor.security.store import digest

FETCH_ERRORS = (GitHubError, httpx.HTTPError, OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError)


def run_resolver(requests):
    # No checkout, shell, GitHub credentials, project configuration, installers or package code.
    with tempfile.TemporaryDirectory() as work:
        process = subprocess.run(
            [sys.executable, "-I", str(Path(__file__).with_name("resolver.py").resolve())],
            input=json.dumps(requests), text=True, capture_output=True, env={}, cwd=work,
            timeout=20, check=True,
        )
    return json.loads(process.stdout)


def enrich(client, repository, result, store, inputs=None):
    inputs = inputs or digest(asdict(result))
    requests = []
    for dep in result.declarations:
        if dep.basis not in {"range", "unpinned"}:
            continue
        if dep.ecosystem == "PyPI" and any(Path(dep.lockfile).is_relative_to(base)
                                           for base in result.incompatible_python):
            continue
        requests.append((dep.ecosystem, dep.name, dep.version, dep.lockfile))
    if result.declarations:
        try:
            result.public = client.confirmed_public(repository)
        except FETCH_ERRORS:
            result.public = False
    if result.public and requests:
        try:
            estimates(repository, requests, result, store)
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
            result.issues.append({"file": ".", "reason": "Version estimation unavailable"})
    signature = digest([inputs, result.commit, [d.to_dict() for d in result.dependencies]])
    if store.get("cyclonedx-inputs:" + repository) != signature:
        store.put("cyclonedx:" + repository, cyclonedx(result))
        store.put("cyclonedx-inputs:" + repository, signature)
    return result


def estimates(repository, requests, result, store):
    key = "estimates:" + repository
    record = store.get(key, {})
    inputs = digest([requests, sys.version, sys.platform])
    if record.get("inputs") != inputs or time.time() >= record.get("expires", 0):
        rows = run_resolver(requests)
        record = {"inputs": inputs, "rows": rows, "expires": time.time() + (86400 if rows else 900)}
        store.put(key, record)
    known = {(d.ecosystem, d.name, d.lockfile) for d in result.dependencies}
    for ecosystem, name, value, path in record["rows"]:
        if (ecosystem, name, path) in known or not valid_package(ecosystem, name, value):
            continue
        known.add((ecosystem, name, path))
        result.dependencies.append(Dependency(repository, ecosystem, name, value, path, "estimated"))
