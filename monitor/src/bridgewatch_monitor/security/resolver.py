"""Bounded metadata-only estimates. Run this file in a child with no inherited credentials."""

import json
import re
import sys
import time
from collections import deque
from urllib.parse import quote

import httpx
from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.version import Version
from semantic_version import NpmSpec
from semantic_version import Version as SemVer


def metadata(client, url):
    with client.stream("GET", url) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > 8 * 1024 * 1024:
                raise ValueError("metadata size limit")
            data.extend(chunk)
        return json.loads(data)


def candidates(client, ecosystem, name, spec):
    if ecosystem == "PyPI":
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,199}", name):
            raise ValueError("invalid PyPI name")
        base = f"https://pypi.org/pypi/{name}"
        releases = metadata(client, base + "/json")["releases"]
        constraint = SpecifierSet(spec)
        versions = []
        for value, files in releases.items():
            try:
                version = Version(value)
                if version.is_prerelease or not constraint.contains(version):
                    continue
                if any(f.get("packagetype") == "bdist_wheel" and not f.get("yanked")
                       and SpecifierSet(f.get("requires_python") or "").contains(".".join(map(str, sys.version_info[:3])))
                       for f in files):
                    versions.append((version, value))
            except ValueError:
                continue
        if not versions:
            raise ValueError("no compatible wheel")
        value = max(versions)[1]
        info = metadata(client, f"{base}/{quote(value, safe='')}/json")["info"]
        children = []
        for raw in info.get("requires_dist") or []:
            requirement = Requirement(raw)
            if not requirement.url and (not requirement.marker or requirement.marker.evaluate({"extra": ""})):
                children.append((re.sub(r"[-_.]+", "-", requirement.name.lower()), str(requirement.specifier)))
        return value, children
    if ecosystem != "npm" or not re.fullmatch(r"(?:@[a-z0-9._~-]+/)?[a-z0-9._~-]+", name) or name in (".", ".."):
        raise ValueError("invalid npm name")
    versions = metadata(client, "https://registry.npmjs.org/" + quote(name, safe=""))["versions"]
    constraint = NpmSpec(spec or "*")
    options = []
    for value in versions:
        try:
            version = SemVer(value)
            if not version.prerelease and constraint.match(version):
                options.append(version)
        except ValueError:
            continue
    value = str(max(options))
    return value, list(versions[value].get("dependencies", {}).items())


def resolve(client, requests):
    # Breadth first so direct declarations are covered before transitive ones.
    deadline = time.monotonic() + 14
    queue = deque(requests[:32])
    seen = set()
    results = []
    while queue and len(seen) < 32 and time.monotonic() < deadline:
        ecosystem, name, spec, path = queue.popleft()
        if not isinstance(spec, str) or len(spec) > 256 or len(name) > 214:
            continue
        key = ecosystem, name, spec, path
        if key in seen:
            continue
        seen.add(key)
        try:
            value, children = candidates(client, ecosystem, name, spec)
        except (httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError):
            continue
        results.append((ecosystem, name, value, path))
        for child, condition in children[:32]:
            queue.append((ecosystem, child, condition, path))
    return results


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (384 * 1024**2, 384 * 1024**2))
    resource.setrlimit(resource.RLIMIT_CPU, (8, 8))
    with httpx.Client(timeout=2, trust_env=False, follow_redirects=False) as client:
        print(json.dumps(resolve(client, json.load(sys.stdin))))
