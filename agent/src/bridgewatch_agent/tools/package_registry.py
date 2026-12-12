"""Package registry tool: what PyPI or npm says about two versions of a package.

Changelogs and code diffs describe the package's own code. Registries hold
the facts that break *installs* and are often left out of changelogs:

- the runtime it needs (PyPI ``requires_python``, npm ``engines.node``), e.g.
  a release that drops Python 3.8;
- its dependencies and their constraints, e.g. "now needs httpx>=0.28", which
  can conflict with the repository's own pins;
- whether a version was yanked (PyPI) or deprecated (npm), so the agent never
  recommends one.

The tool reads the public JSON APIs of pypi.org and registry.npmjs.org. The
hosts are fixed here; the model only supplies a package name and versions,
which must match strict patterns, so it cannot make the tool fetch anything
else. No credentials are needed or sent.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import httpx

TIMEOUT_SECONDS = 20.0
PYPI = "https://pypi.org/pypi"
NPM = "https://registry.npmjs.org"
# PyPI project names (PEP 508) and npm names (optionally @scope/name).
PYPI_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$")
NPM_NAME = re.compile(r"^(?:@[a-z0-9][a-z0-9._~-]*/)?[a-z0-9][a-z0-9._~-]*$")
VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.+_-]*$")
# The name at the start of a requirement such as "httpx<1,>=0.23.0; python_version>='3.8'".
REQUIREMENT_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
# The environment marker of a requirement installed only with an extra.
EXTRA_MARKER = re.compile(r";.*\bextra\s*==")


class RegistryLookupError(Exception):
    """The registry has no such package or version, or could not be reached."""


def create_package_registry_tools(
    *, client: httpx.Client | None = None
) -> tuple[Callable[..., dict[str, Any]], ...]:
    """Create the registry tool. ``client`` is injectable for tests."""
    http = client or httpx.Client(timeout=TIMEOUT_SECONDS, headers={"Accept": "application/json"})

    def get_json(url: str) -> dict[str, Any]:
        try:
            response = http.get(url)
        except httpx.HTTPError as error:
            raise RegistryLookupError(f"the registry could not be reached ({type(error).__name__})") from None
        if response.status_code == 404:
            raise RegistryLookupError(f"not found: {url}")
        if response.status_code != 200:
            raise RegistryLookupError(f"the registry answered {response.status_code} for {url}")
        return response.json()

    def pypi_version(name: str, version: str) -> dict[str, Any]:
        info = get_json(f"{PYPI}/{name}/{version}/json")
        details = info.get("info") or {}
        uploads = [u.get("upload_time_iso_8601") for u in info.get("urls") or [] if u.get("upload_time_iso_8601")]
        required, optional = {}, 0
        for requirement in details.get("requires_dist") or []:
            # Requirements only installed with an extra ("pkg[extra]") are
            # counted, not diffed: they don't affect a plain install.
            if EXTRA_MARKER.search(requirement):
                optional += 1
                continue
            match = REQUIREMENT_NAME.match(requirement)
            if match:
                required[match.group(1).lower().replace("_", "-")] = requirement.strip()
        return {
            "version": details.get("version", version),
            "released": min(uploads) if uploads else None,
            "runtime": details.get("requires_python") or None,
            "dependencies": required,
            "optional_dependencies": optional,
            "yanked": bool(details.get("yanked")),
            "yanked_reason": details.get("yanked_reason") or None,
        }

    def npm_version(name: str, version: str) -> dict[str, Any]:
        info = get_json(f"{NPM}/{quote(name, safe='@')}/{version}")
        dependencies = {**(info.get("peerDependencies") or {}), **(info.get("dependencies") or {})}
        return {
            "version": info.get("version", version),
            "runtime": (info.get("engines") or {}).get("node"),
            "dependencies": {dep: f"{dep}@{spec}" for dep, spec in sorted(dependencies.items())},
            "deprecated": info.get("deprecated") or None,
        }

    def check_package_versions(ecosystem: str, name: str, from_version: str, to_version: str = "") -> dict[str, Any]:
        """Compare two published versions of a package on PyPI or npm.

        Use this to find install-breaking changes a changelog may not mention:
        a new minimum Python or Node version, added or tightened dependencies
        (which can conflict with the repository's own pins), and whether a
        version was yanked or deprecated. Works for any public package, not
        only the one that changed, e.g. to check a dependency it now needs.

        Args:
            ecosystem: "pypi" or "npm".
            name: The package name, e.g. "openai" or "@anthropic-ai/sdk".
            from_version: The version the repository uses, e.g. "3.36.0".
            to_version: The newer version; defaults to the latest published one.

        Returns:
            ``from`` and ``to`` (runtime requirement, dependencies, yanked or
            deprecated, release date on PyPI), ``latest``, and ``changes``:
            runtime change plus dependencies added, removed or re-constrained.
            On failure, an ``error`` explaining why.
        """
        ecosystem = ecosystem.strip().lower()
        name, from_version, to_version = name.strip(), from_version.strip().removeprefix("v"), \
            to_version.strip().removeprefix("v")
        if ecosystem not in ("pypi", "npm"):
            return {"error": 'ecosystem must be "pypi" or "npm"'}
        if not (PYPI_NAME if ecosystem == "pypi" else NPM_NAME).match(name):
            return {"error": f"{name!r} is not a valid {ecosystem} package name"}
        for version in (from_version, to_version):
            if version and not VERSION.match(version):
                return {"error": f"{version!r} is not a valid version"}
        try:
            if ecosystem == "pypi":
                latest = (get_json(f"{PYPI}/{name}/json").get("info") or {}).get("version")
                lookup = pypi_version
                page = f"https://pypi.org/project/{name}/"
            else:
                latest = get_json(f"{NPM}/{quote(name, safe='@')}/latest").get("version")
                lookup = npm_version
                page = f"https://www.npmjs.com/package/{name}"
            older = lookup(name, from_version)
            newer = lookup(name, to_version or latest)
        except RegistryLookupError as error:
            return {"error": str(error)}

        before, after = older["dependencies"], newer["dependencies"]
        return {
            "package": f"{ecosystem}:{name}",
            "registry_url": page,
            "latest": latest,
            "from": older,
            "to": newer,
            "changes": {
                "runtime": None if older["runtime"] == newer["runtime"]
                else {"from": older["runtime"], "to": newer["runtime"]},
                "dependencies_added": [after[d] for d in sorted(set(after) - set(before))],
                "dependencies_removed": [before[d] for d in sorted(set(before) - set(after))],
                "dependencies_changed": [
                    {"from": before[d], "to": after[d]} for d in sorted(set(before) & set(after)) if before[d] != after[d]
                ],
            },
        }

    return (check_package_versions,)
