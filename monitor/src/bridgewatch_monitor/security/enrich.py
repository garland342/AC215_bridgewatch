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
from bridgewatch_monitor.security.sbom import cyclonedx, parse_bom, supplement
from bridgewatch_monitor.security.store import digest

FETCH_ERRORS = (GitHubError, httpx.HTTPError, OSError, ValueError, TypeError, AttributeError, KeyError, RecursionError)


def github_bom(client, repository, result, store, inputs):
    key = "github-sbom:" + repository
    record = store.get(key, {})
    now = time.time()
    if record.get("inputs") != inputs or now >= record.get("expires", 0):
        record = {"inputs": inputs}
    try:
        if "expires" not in record:
            record.update(job=client.request_sbom(repository), expires=now + 1800)
        if "job" in record:
            document = client.fetch_sbom(repository, record["job"])
            if document is None:
                store.put(key, record)
                return "pending"
            items = parse_bom(document, repository, "GitHub dependency graph")
            record = {"inputs": inputs, "components": [asdict(item) for item in items], "expires": now + 86400}
            store.put(key, record)
        if "components" in record:
            supplement(result, [Dependency(**item) for item in record["components"]])
            return "available"
    except FETCH_ERRORS:
        store.put(key, {"inputs": inputs, "expires": now + 3600})
    return "unavailable"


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
    result.sbom_status = github_bom(client, repository, result, store, inputs)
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
