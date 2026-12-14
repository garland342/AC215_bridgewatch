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

The BridgeWatch GitHub App runs the same logic automatically
(``installations.py``): when a repository installs the App, and again
whenever a push changes one of its dependency files. Every change to
``subscribers.json`` goes through ``_update``, which locks, validates and
replaces the file atomically, so these writers can't corrupt it or erase
each other's changes.

Parsing is deliberately small: package names (and an exact ``==`` pin, for
the report) from the three common formats. Lockfiles, ``setup.py`` and
``setup.cfg`` are not read yet.
"""

from __future__ import annotations

import fcntl
import json
import re
import tomllib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from packaging.version import InvalidVersion, Version

from bridgewatch_monitor.github import GitHubClient
from bridgewatch_monitor.models import Source
from bridgewatch_monitor.notify import REPOSITORY_PATTERN, load_subscribers
from bridgewatch_monitor.registries import LatestLookup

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
    # Exact versions from lock files: (ecosystem, normalized name) -> version.
    # Only used for packages the dependency files declare: a lock file also
    # lists every transitive package, which the repository doesn't use itself.
    locked: dict[tuple[str, str], str] = field(default_factory=dict)
    # Integrations whose version is unknown (no pin, no lock file), with the
    # latest release at discovery time: what a fresh install gets.
    assumed: dict[str, str] = field(default_factory=dict)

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


# Lock files: the exact versions an install resolved, for repositories that
# don't pin exact versions in their dependency files.
LOCK_FILES = {"uv.lock", "poetry.lock", "Pipfile.lock", "package-lock.json", "yarn.lock", "pnpm-lock.yaml"}


def is_lock_file(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return parts[-1] in LOCK_FILES and not any(part in SKIPPED_FOLDERS for part in parts[:-1])


def parse_lock_file(path: str, text: str) -> dict[tuple[str, str], str]:
    """Return ``(ecosystem, name) -> version`` for every package a lock file resolved.

    A package locked at several versions (npm can nest copies) keeps the
    lowest: the oldest copy in use is the one most likely to be affected. An
    unreadable file locks nothing.
    """
    name = PurePosixPath(path).name
    found: list[tuple[str, str, str]] = []
    try:
        if name in ("uv.lock", "poetry.lock"):
            for package in tomllib.loads(text).get("package", []):
                if isinstance(package, dict) and isinstance(package.get("name"), str):
                    found.append(("pypi", package["name"], str(package.get("version", ""))))
        elif name == "Pipfile.lock":
            data = json.loads(text)
            for section in ("default", "develop"):
                for package, info in (data.get(section) or {}).items():
                    if isinstance(info, dict) and isinstance(info.get("version"), str):
                        found.append(("pypi", package, info["version"].lstrip("=")))
        elif name == "package-lock.json":
            data = json.loads(text)
            # Lockfile v2/v3: "packages" keyed by install path; v1: "dependencies".
            for key, info in (data.get("packages") or {}).items():
                if key.startswith("node_modules/") and isinstance(info, dict) and isinstance(info.get("version"), str):
                    found.append(("npm", key.rsplit("node_modules/", 1)[1], info["version"]))
            for package, info in (data.get("dependencies") or {}).items():
                if isinstance(info, dict) and isinstance(info.get("version"), str):
                    found.append(("npm", package, info["version"]))
        elif name == "yarn.lock":
            # Blocks like:  "axios@^1.6.0", axios@^1.7.0:\n  version "1.7.2"
            # (Yarn 2+ writes `version: 1.7.2` and `axios@npm:^1.6.0`.)
            current: list[str] = []
            for line in text.splitlines():
                if line and not line.startswith((" ", "#")) and line.rstrip().endswith(":"):
                    current = [spec.strip().strip('"') for spec in line.rstrip()[:-1].split(",")]
                    continue
                match = re.match(r'^\s+version:?\s+"?([^"\s]+)"?', line)
                if match and current:
                    for spec in current:
                        package = spec[: spec.rfind("@")] if spec.rfind("@") > 0 else spec
                        found.append(("npm", package, match.group(1)))
                    current = []
        elif name == "pnpm-lock.yaml":
            # Package keys like "/axios@1.7.2:", "axios@1.7.2:" or "/@scope/pkg@1.0.0(peer@2):".
            for match in re.finditer(r"^\s+'?/?((?:@[^@/\s]+/)?[^@/\s']+)@(\d[^:('\s]*)", text, re.MULTILINE):
                found.append(("npm", match.group(1), match.group(2)))
    except (tomllib.TOMLDecodeError, json.JSONDecodeError, AttributeError):
        return {}

    versions: dict[tuple[str, str], str] = {}
    for ecosystem, package, version in found:
        if not version or not version[0].isdigit():
            continue
        key = (ecosystem, normalize(ecosystem, package))
        try:
            if key not in versions or Version(version) < Version(versions[key]):
                versions[key] = version
        except InvalidVersion:
            versions.setdefault(key, version)
    return versions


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


def discover(
    repository: str, sources: list[Source], github: GitHubClient, *, latest: LatestLookup | None = None
) -> Discovery:
    """Read a repository's dependency files on GitHub and match them to integrations.

    Versions, most reliable first: an exact pin in a dependency file
    (``openai==3.58.0``); the version a lock file resolved; otherwise, if
    ``latest`` is given, the latest release now (``assumed``), since that is
    what a fresh install gets.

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
    for path in sorted(path for path in paths if is_lock_file(path))[:MAX_FILES]:
        for key, version in parse_lock_file(path, github.file_text(repository, path, commit)).items():
            if key not in discovery.locked or _older(version, discovery.locked[key]):
                discovery.locked[key] = version

    owners = {
        (package.ecosystem, normalize(package.ecosystem, package.name)): source.integration
        for source in sources
        for package in source.packages
    }
    for dependency in discovery.dependencies:
        integration = owners.get((dependency.ecosystem, dependency.name))
        if integration is not None:
            discovery.integrations.setdefault(integration, []).append(dependency)

    if latest is not None:
        known = pinned_versions(discovery)
        for integration, found in discovery.integrations.items():
            if integration not in known:
                version = latest(found[0].ecosystem, found[0].name)
                if version:
                    discovery.assumed[integration] = version
    return discovery


def _older(version: str, than: str) -> bool:
    try:
        return Version(version) < Version(than)
    except InvalidVersion:
        return False


def pinned_versions(discovery: Discovery) -> dict[str, str]:
    """Return the exact version pinned per integration, for notify's up-to-date skip.

    With several declarations, the lowest pin wins: the oldest version in use
    is the one most likely to be affected. A declaration without an exact pin
    (``openai>=3``, or just ``openai``) takes the version its lock file
    resolved; if there is none, the integration is left out here (see
    ``Discovery.assumed``).
    """
    versions = {}
    for integration, found in discovery.integrations.items():
        pins = [dependency.pinned or discovery.locked.get((dependency.ecosystem, dependency.name)) for dependency in found]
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
    path: Path,
    now: datetime | None = None,
    since: str | None = None,
    installation_id: int | None = None,
    subscribed_by: str = "`bridgewatch-monitor subscribe`",
) -> dict:
    """Add or update the repository's entry in ``subscribers.json``; return the entry.

    A repository already subscribed keeps its ``since`` (re-running after a
    dependency change must not replay changes it already heard about), and
    gets the newly derived integrations and the given delivery. ``since``
    overrides both, e.g. to deliver recent past changes when testing.

    Args:
        installation_id: The GitHub App installation covering the
            repository. When omitted, an installation already recorded for
            the repository is kept, so re-subscribing by hand doesn't
            disconnect a repository from the App.
        subscribed_by: Who subscribed it, for the human-readable notes.

    Raises:
        SubscribeError: The repository uses none of the monitored integrations.
        SubscriberError: The resulting file would be invalid (nothing is written).
    """
    if not discovery.integrations:
        raise SubscribeError(
            f"{discovery.repository} declares no package BridgeWatch monitors "
            f"({len(discovery.dependencies)} packages found in {len(discovery.files)} files); not subscribed"
        )
    moment = (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ")
    packages = ", ".join(
        f"{dependency.name}{'==' + dependency.pinned if dependency.pinned else ''} ({dependency.path})"
        for found in discovery.integrations.values() for dependency in found
    )

    def change(entries: list[dict]) -> dict:
        existing = _find(entries, discovery.repository)
        entry = {
            "repository": discovery.repository,
            "integrations": sorted(discovery.integrations),
            "since": since or (existing["since"] if existing else moment),
            "delivery": delivery,
            "notes": f"Subscribed by {subscribed_by} on {moment[:10]} from {packages}.",
        }
        versions = pinned_versions(discovery)
        # An assumed version is "latest when the repository connected"; a later
        # discovery (after a push) keeps the first assumption, or releases in
        # between would silently count as already installed.
        previously = set((existing or {}).get("assumed", []))
        earlier = (existing or {}).get("versions", {})
        assumed = {
            integration: earlier.get(integration, version) if integration in previously else version
            for integration, version in discovery.assumed.items()
            if integration not in versions
        }
        versions |= assumed
        if versions:
            entry["versions"] = versions
        if assumed:
            entry["assumed"] = sorted(assumed)
        recorded = installation_id or (existing or {}).get("installation_id")
        if recorded:
            entry["installation_id"] = recorded
        if existing:
            entries[entries.index(existing)] = entry
        else:
            entries.append(entry)
        return entry

    return _update(path, sources, change)


def unsubscribe(repository: str, sources: list[Source], *, path: Path) -> bool:
    """Remove the repository's entry; return whether there was one.

    Removing an absent repository is not an error, so a repeated uninstall
    event (or one for a repository that was never subscribed) is harmless.
    """
    def change(entries: list[dict]) -> bool:
        existing = _find(entries, repository)
        if existing is None:
            return False
        entries.remove(existing)
        return True

    return _update(path, sources, change)


def unsubscribe_installation(installation_id: int, sources: list[Source], *, path: Path) -> list[str]:
    """Remove every entry recorded for one App installation; return their repositories."""
    def change(entries: list[dict]) -> list[str]:
        removed = [entry for entry in entries if entry.get("installation_id") == installation_id]
        for entry in removed:
            entries.remove(entry)
        return [entry["repository"] for entry in removed]

    return _update(path, sources, change)


def rename(old: str, new: str, sources: list[Source], *, path: Path) -> bool:
    """Record that a subscribed repository was renamed or transferred; return whether it was subscribed.

    Everything else about the subscription (``since``, pins, installation)
    stays: it is the same repository under a new name.
    """
    def change(entries: list[dict]) -> bool:
        existing = _find(entries, old)
        if existing is None:
            return False
        duplicate = _find(entries, new)
        if duplicate is not None:  # e.g. renamed back and forth while offline
            entries.remove(duplicate)
        existing["repository"] = new
        return True

    return _update(path, sources, change)


def subscribed_integrations(path: Path, repository: str) -> set[str] | None:
    """The integrations ``repository`` is subscribed to, or ``None`` if it isn't subscribed.

    Read before a re-subscription, to tell which watched packages a push
    *added* (see ``installations.sync_repository``). Names compare
    case-insensitively, like everywhere else in this file.
    """
    with _locked(path):
        data = _read(path)
    entry = _find(data["subscribers"], repository)
    return None if entry is None else set(entry.get("integrations", []))


def subscribed_repositories(path: Path) -> dict[str, int | None]:
    """Return every subscribed repository with its installation id (``None`` if subscribed by hand)."""
    with _locked(path):
        data = _read(path)
    return {entry["repository"]: entry.get("installation_id") for entry in data["subscribers"]}


# -- safe changes to subscribers.json -------------------------------------------


def _find(entries: list[dict], repository: str) -> dict | None:
    # GitHub names are case-insensitive: Owner/Repo and owner/repo are the same repository.
    return next((e for e in entries if e.get("repository", "").lower() == repository.lower()), None)


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"subscribers": []}


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Hold an exclusive lock on ``subscribers.json`` for the duration of a read-change-write.

    The webhook server (several events at once), ``app-sync`` and a manual
    ``subscribe`` can all change the file. Without a lock two of them could
    read the same version, each make a change, and the second write would
    silently erase the first ("lost update").

    ``fcntl.flock`` is an advisory lock taken by the operating system on a
    separate ``.lock`` file: every writer here asks for it and waits its turn.
    The OS releases it automatically if the process dies, so a crash can't
    leave the file locked forever. It works between threads too, because
    each call opens its own file handle. (macOS and Linux only, like the
    rest of the monitor's tooling; a database replaces this in the cloud.)
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def _update[T](path: Path, sources: list[Source], change: Callable[[list[dict]], T]) -> T:
    """Apply ``change`` to the subscriber list under the lock, then validate and save.

    The new content is written to a temporary file, checked with the same
    rules ``notify`` applies, and only then moved over the real file. The move
    is atomic, so readers (``notify``, the dashboard API) see either the old
    file or the new one, never half of one, and an invalid result is never
    saved.
    """
    with _locked(path):
        data = _read(path)
        result = change(data["subscribers"])
        candidate = path.with_name(path.name + ".tmp")
        candidate.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        try:
            load_subscribers(sources, candidate)
        except Exception:
            candidate.unlink()
            raise
        candidate.replace(path)
        return result
