"""Subscribe a repository to the changes that matter to it (``bridgewatch-monitor subscribe``).

Instead of writing a ``subscribers.json`` entry by hand, read the repository's
own dependency files on GitHub and derive what it should hear about:

1. list the files on its default branch (two requests, whatever its size);
2. read every ``requirements*.txt``, ``pyproject.toml`` and ``package.json``,
   skipping vendored and generated folders;
3. map the packages found to integrations through ``sources.json``
   (``"packages"`` of each source, e.g. pypi ``openai`` -> ``openai``);
4. add or update the repository's entry in ``subscribers.json``, subscribed
   from now on.

This is the logic a GitHub App would run when a repository installs
BridgeWatch, and again whenever a push changes a dependency file. Until
then, re-run the command after dependencies change.

Parsing is deliberately small: package names (and an exact ``==`` pin, for
the report) from the three common formats. Lockfiles, ``setup.py`` and
``setup.cfg`` are not read yet.
"""

from __future__ import annotations

import json
import re
import tomllib
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from packaging.version import InvalidVersion, Version

from bridgewatch_monitor.github import GitHubClient
from bridgewatch_monitor.models import Source
from bridgewatch_monitor.notify import DEFAULT_SUBSCRIBERS_PATH, REPOSITORY_PATTERN, load_subscribers

# Folders whose dependency files are not the repository's own.
SKIPPED_FOLDERS = {"node_modules", ".venv", "venv", "env", "site-packages", "vendor", "dist", "build", ".git", ".tox"}
# At most this many dependency files are read (a monorepo can have hundreds).
MAX_FILES = 50

_REQUIREMENT_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_EXACT_PIN = re.compile(r"==\s*([A-Za-z0-9.+!_-]+)")


class SubscribeError(ValueError):
    """The repository can't be subscribed (with the reason)."""


@dataclass(frozen=True)
class Dependency:
    """One declared package. ``pinned`` is the exact version for ``==`` pins."""

    ecosystem: str  # "pypi" or "npm"
    name: str
    path: str  # the file that declares it
    pinned: str | None = None


@dataclass
class Discovery:
    """What ``discover`` found in a repository."""

    repository: str
    branch: str
    commit: str
    files: list[str] = field(default_factory=list)
    dependencies: list[Dependency] = field(default_factory=list)
    integrations: dict[str, list[Dependency]] = field(default_factory=dict)  # integration -> its packages

    @property
    def unmonitored(self) -> list[Dependency]:
        matched = {id(dependency) for found in self.integrations.values() for dependency in found}
        return [dependency for dependency in self.dependencies if id(dependency) not in matched]


# -- parsing --------------------------------------------------------------------


def normalize(ecosystem: str, name: str) -> str:
    """PyPI compares names case-insensitively with ``-``, ``_`` and ``.`` equal; npm names are exact."""
    return re.sub(r"[-_.]+", "-", name).lower() if ecosystem == "pypi" else name


def is_dependency_file(path: str) -> bool:
    parts = PurePosixPath(path).parts
    if any(part in SKIPPED_FOLDERS for part in parts[:-1]):
        return False
    name = parts[-1]
    return name in {"pyproject.toml", "package.json"} or (name.startswith("requirements") and name.endswith(".txt"))


def parse_dependency_file(path: str, text: str) -> list[Dependency]:
    """Return the packages a dependency file declares; an unreadable file declares none."""
    name = PurePosixPath(path).name
    if name == "package.json":
        return _parse_package_json(path, text)
    if name == "pyproject.toml":
        return _parse_pyproject(path, text)
    return _parse_requirements(path, text)


def _parse_requirements(path: str, text: str) -> list[Dependency]:
    found = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        # Options (-r other.txt, -e ., --index-url) and URLs are not package names.
        if not line or line.startswith("-") or "://" in line:
            continue
        match = _REQUIREMENT_NAME.match(line)
        if match:
            pin = _EXACT_PIN.search(line)
            found.append(Dependency("pypi", normalize("pypi", match.group(1)), path, pin.group(1) if pin else None))
    return found


def _parse_pyproject(path: str, text: str) -> list[Dependency]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return []
    requirements = list(data.get("project", {}).get("dependencies", []))
    for extra in data.get("project", {}).get("optional-dependencies", {}).values():
        requirements.extend(extra)
    for group in data.get("dependency-groups", {}).values():
        requirements.extend(item for item in group if isinstance(item, str))
    found = _parse_requirements(path, "\n".join(item for item in requirements if isinstance(item, str)))
    # Poetry lists dependencies as a table: name = "version".
    for name, spec in data.get("tool", {}).get("poetry", {}).get("dependencies", {}).items():
        if name.lower() != "python":
            pin = spec if isinstance(spec, str) and re.fullmatch(r"[0-9][0-9A-Za-z.+!_-]*", spec) else None
            found.append(Dependency("pypi", normalize("pypi", name), path, pin))
    return found


def _parse_package_json(path: str, text: str) -> list[Dependency]:
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    found = []
    for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        for name, spec in (data.get(section) or {}).items():
            pin = spec if isinstance(spec, str) and re.fullmatch(r"[0-9][0-9A-Za-z.+_-]*", spec) else None
            found.append(Dependency("npm", name, path, pin))
    return found


# -- discovery and subscription ------------------------------------------------


def discover(repository: str, sources: list[Source], github: GitHubClient) -> Discovery:
    """Read a repository's dependency files on GitHub and match them to integrations.

    Raises:
        SubscribeError: Not a repository name.
        GitHubError: The repository or a file can't be read.
    """
    if not REPOSITORY_PATTERN.match(repository):
        raise SubscribeError(f'"{repository}" is not a GitHub repository name like owner/name')
    branch, commit, paths = github.repository_files(repository)
    discovery = Discovery(repository, branch, commit)
    discovery.files = sorted(path for path in paths if is_dependency_file(path))[:MAX_FILES]
    for path in discovery.files:
        discovery.dependencies.extend(parse_dependency_file(path, github.file_text(repository, path, commit)))

    owners = {
        (package.ecosystem, normalize(package.ecosystem, package.name)): source.integration
        for source in sources
        for package in source.packages
    }
    for dependency in discovery.dependencies:
        integration = owners.get((dependency.ecosystem, dependency.name))
        if integration is not None:
            discovery.integrations.setdefault(integration, []).append(dependency)
    return discovery


def pinned_versions(discovery: Discovery) -> dict[str, str]:
    """Return the exact version pinned per integration, for notify's up-to-date skip.

    With several declarations, the lowest pin wins: the oldest version in use
    is the one most likely to be affected. An integration with any unpinned
    declaration (``openai>=3``) is left out, because its version is unknown
    and nothing must be skipped for it.
    """
    versions = {}
    for integration, found in discovery.integrations.items():
        pins = [dependency.pinned for dependency in found]
        if not pins or None in pins:
            continue
        try:
            versions[integration] = str(min(Version(pin) for pin in pins))
        except InvalidVersion:
            continue
    return versions


def subscribe(
    discovery: Discovery,
    sources: list[Source],
    *,
    delivery: str,
    path: Path = DEFAULT_SUBSCRIBERS_PATH,
    now: datetime | None = None,
    since: str | None = None,
) -> dict:
    """Add or update the repository's entry in ``subscribers.json``; return the entry.

    A repository already subscribed keeps its ``since`` (re-running after a
    dependency change must not replay changes it already heard about), and
    gets the newly derived integrations and the given delivery. ``since``
    overrides both, e.g. to deliver recent past changes when testing.

    Raises:
        SubscribeError: The repository uses none of the monitored integrations.
        SubscriberError: The resulting file would be invalid (nothing is written).
    """
    if not discovery.integrations:
        raise SubscribeError(
            f"{discovery.repository} declares no package BridgeWatch monitors "
            f"({len(discovery.dependencies)} packages found in {len(discovery.files)} files); not subscribed"
        )
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"subscribers": []}
    entries = data["subscribers"]
    existing = next((entry for entry in entries if entry.get("repository") == discovery.repository), None)
    moment = (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    packages = ", ".join(
        f"{dependency.name}{'==' + dependency.pinned if dependency.pinned else ''} ({dependency.path})"
        for found in discovery.integrations.values() for dependency in found
    )
    entry = {
        "repository": discovery.repository,
        "integrations": sorted(discovery.integrations),
        "since": since or (existing["since"] if existing else moment),
        "delivery": delivery,
        "notes": f"Subscribed by `bridgewatch-monitor subscribe` on {moment[:10]} from {packages}.",
    }
    versions = pinned_versions(discovery)
    if versions:
        entry["versions"] = versions
    if existing:
        entries[entries.index(existing)] = entry
    else:
        entries.append(entry)

    # Validate before writing, with the same rules notify applies.
    candidate = path.with_name(path.name + ".tmp")
    candidate.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        load_subscribers(sources, candidate)
    except Exception:
        candidate.unlink()
        raise
    candidate.replace(path)
    return entry
