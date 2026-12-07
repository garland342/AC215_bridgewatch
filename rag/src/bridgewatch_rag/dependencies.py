"""Dependency extraction and query generation for an uploaded repository.

This is the first step of the dashboard's pipeline: find the packages a
repository declares, the version it uses of each, the latest version the
documentation database knows about, and the question to ask the
documentation search about the gap:

    "Are there any code breaking changes in openai between version 3.36.1
     and the latest version 3.49.0?"

Supported manifests: ``requirements*.txt``, ``pyproject.toml`` (PEP 621,
PEP 735 dependency groups and Poetry) and ``package.json``. Parsing is
deliberately lenient: a line or entry that cannot be understood is skipped,
not reported as an error, because a repository's manifests are often
partially hand-written.

The latest versions come from the documents the upstream monitor ingested,
not from the public registries, so a query never names a version the search
has no documentation for. A monitored source declares the packages its
releases are versions of (``packages`` in ``monitor/sources.json``); every
document ingested from it carries them in its metadata next to
``sdk_version``. Dependencies no monitored source declares get
``latest_version = None``.
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

Ecosystem = Literal["pypi", "npm"]
# (ecosystem, normalized package name) -> newest ingested release version.
LatestVersions = Mapping[tuple[str, str], str]

# Directories that hold installed or generated files, never the project's own manifests.
IGNORED_DIRECTORIES = frozenset(
    {".git", ".venv", "venv", "env", "node_modules", "__pycache__", "site-packages", "build", "dist", ".tox"}
)
# A repository with more manifests than this is unusual; stop rather than walk forever.
MAX_MANIFESTS = 50

# "name[extras] specifier ; markers", per PEP 508 (URL requirements are skipped).
_REQUIREMENT = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(?:\[[^\]]*\])?\s*([^;@]*)")
_PINNED = re.compile(r"===?\s*([0-9][A-Za-z0-9.!+*-]*)")
# The lower bound of a range: ">=1.2", "~=1.2", "^1.2", "~1.2", ">1.2".
_LOWER_BOUND = re.compile(r"(?:>=|~=|\^|~|>)\s*v?([0-9][A-Za-z0-9.!+*-]*)")
_VERSION = re.compile(r"([0-9]+(?:\.[0-9A-Za-z*]+)*(?:[-+][0-9A-Za-z.-]+)?)")

# Every (package, release version) pair among ingested documents. Only plain
# numeric versions count: the monitor ingests prereleases too ("4.0.0-beta.1",
# "3.50.0a1") but records no prerelease flag, and a beta is not "the latest
# version" a repository should be compared against. Superseded documents
# (is_current = false) still count: each one proves its version was released.
LATEST_VERSIONS_SQL = r"""
SELECT DISTINCT
    package->>'ecosystem' AS ecosystem,
    package->>'name' AS name,
    d.metadata->>'sdk_version' AS version
FROM documents d
CROSS JOIN LATERAL jsonb_path_query(d.metadata, '$.packages[*]') AS package
WHERE d.tenant_id = %(tenant)s
  AND d.repo_id = ANY(%(collections)s)
  AND d.metadata->>'sdk_version' ~ '^[0-9]+(\.[0-9]+)*$'
"""


@dataclass(frozen=True)
class Dependency:
    """One declared dependency and the query generated for it.

    Attributes:
        name: Normalized package name (PyPI names lowercased, ``_``/``.`` as ``-``).
        ecosystem: Which registry the name belongs to.
        specifier: The version constraint as written, e.g. ``==3.36.1`` or ``^1.2``.
        version: The version the repository uses: the pin, or the lowest version
            the constraint allows. ``None`` when nothing is constrained.
        pinned: Whether ``version`` is exact (``==``) rather than a lower bound.
        latest_version: The newest release the upstream monitor ingested
            documentation for; ``None`` when no monitored source covers it.
        manifest: The file that declared it, relative to the repository root.
        query: The documentation search question for this dependency.
    """

    name: str
    ecosystem: Ecosystem
    specifier: str
    version: str | None
    pinned: bool
    manifest: str
    latest_version: str | None = None
    query: str = ""


def extract_dependencies(src_dir: Path, *, latest_versions: LatestVersions | None = None) -> list[Dependency]:
    """Find every dependency declared under ``src_dir`` and generate its query.

    The first declaration of a name wins, except that a pinned declaration
    replaces an unpinned one (``requirements.txt`` pins what ``pyproject.toml``
    only bounds). ``latest_versions`` comes from ``ingested_latest_versions``;
    ``None`` leaves every ``latest_version`` unset.
    """
    found: dict[tuple[str, str], Dependency] = {}
    for dependency in _declared(src_dir):
        key = (dependency.ecosystem, dependency.name)
        current = found.get(key)
        if current is None or (dependency.pinned and not current.pinned):
            found[key] = dependency
    dependencies = sorted(found.values(), key=lambda item: (item.ecosystem, item.name))
    latest = latest_versions or {}
    dependencies = [replace(item, latest_version=latest.get((item.ecosystem, item.name))) for item in dependencies]
    return [replace(item, query=build_query(item)) for item in dependencies]


def ingested_latest_versions(connection: Any, *, tenant: str, collections: Sequence[str]) -> dict[tuple[str, str], str]:
    """The newest ingested release of every package monitored sources declare.

    Versions are compared numerically (3.10.0 > 3.9.0), not by publish date,
    so a backported patch release published after a newer major does not
    count as the latest.
    """
    from psycopg.rows import dict_row

    newest: dict[tuple[str, str], tuple[tuple[int, ...], str]] = {}
    # dict_row regardless of how the caller's connection was configured.
    with connection.cursor(row_factory=dict_row) as cursor:
        rows = cursor.execute(LATEST_VERSIONS_SQL, {"tenant": tenant, "collections": list(collections)}).fetchall()
    for row in rows:
        if not (row["ecosystem"] and row["name"]):
            continue
        key = (row["ecosystem"], _normalize(row["ecosystem"], row["name"]))
        version = row["version"]
        order = tuple(int(part) for part in version.split("."))
        if key not in newest or order > newest[key][0]:
            newest[key] = (order, version)
    return {key: version for key, (_, version) in newest.items()}


def build_query(dependency: Dependency) -> str:
    """The question sent to documentation search for one dependency.

    Version numbers are spelled out because keyword search matches them
    exactly against changelog section titles.
    """
    current = f"version {dependency.version}" if dependency.version else "the version in use"
    latest = f"the latest version {dependency.latest_version}" if dependency.latest_version else "the latest version"
    return f"Are there any code breaking changes in {dependency.name} between {current} and {latest}?"


def _normalize(ecosystem: str, name: str) -> str:
    # PyPI treats Foo_Bar, foo.bar and foo-bar as one project; npm names are already lowercase.
    return re.sub(r"[-_.]+", "-", name).lower() if ecosystem == "pypi" else name


def _declared(src_dir: Path) -> Iterator[Dependency]:
    for count, path in enumerate(_manifests(src_dir)):
        if count >= MAX_MANIFESTS:
            return
        relative = path.relative_to(src_dir).as_posix()
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            if path.name == "package.json":
                yield from _from_package_json(json.loads(text), relative)
            elif path.name == "pyproject.toml":
                yield from _from_pyproject(tomllib.loads(text), relative)
            else:
                yield from _from_requirements(text.splitlines(), relative)
        except (OSError, ValueError, AttributeError, TypeError):
            # Unreadable or malformed manifest (tomllib.TOMLDecodeError is a ValueError).
            continue


def _manifests(src_dir: Path) -> Iterator[Path]:
    matches = []
    for directory, subdirectories, files in src_dir.walk():
        subdirectories[:] = [name for name in subdirectories if name not in IGNORED_DIRECTORIES]
        for name in files:
            if name in ("pyproject.toml", "package.json") or (name.startswith("requirements") and name.endswith(".txt")):
                path = directory / name
                if path.is_file() and not path.is_symlink():
                    matches.append(path)
    yield from sorted(matches)


def _from_requirements(lines: Iterable[str], manifest: str) -> Iterator[Dependency]:
    for line in lines:
        line = line.split(" #", 1)[0].strip()
        if not line or line.startswith(("#", "-", "git+", "http:", "https:", "file:")):
            continue
        dependency = _pep508(line, manifest)
        if dependency:
            yield dependency


def _from_pyproject(data: dict, manifest: str) -> Iterator[Dependency]:
    project = data.get("project", {})
    requirements: list = list(project.get("dependencies", []))
    for group in project.get("optional-dependencies", {}).values():
        requirements += group
    for group in data.get("dependency-groups", {}).values():
        requirements += group  # entries may be {include-group = ...} tables; _pep508 skips those
    for requirement in requirements:
        if isinstance(requirement, str):
            dependency = _pep508(requirement, manifest)
            if dependency:
                yield dependency

    poetry = data.get("tool", {}).get("poetry", {})
    tables = [poetry.get("dependencies", {}), poetry.get("dev-dependencies", {})]
    tables += [group.get("dependencies", {}) for group in poetry.get("group", {}).values()]
    for table in tables:
        for name, spec in table.items():
            if name.lower() == "python":
                continue
            if isinstance(spec, dict):
                spec = spec.get("version", "")
            if isinstance(spec, str):
                yield _make(name, "pypi", spec, manifest, pinned=bool(re.fullmatch(r"=?=?\s*[0-9][\w.]*", spec.strip())))


def _from_package_json(data: dict, manifest: str) -> Iterator[Dependency]:
    for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        for name, spec in (data.get(section) or {}).items():
            if not isinstance(spec, str) or spec.startswith(("workspace:", "file:", "link:", "git", "http")):
                continue
            yield _make(name, "npm", spec, manifest, pinned=bool(re.fullmatch(r"=?v?[0-9][\w.+-]*", spec.strip())))


def _pep508(requirement: str, manifest: str) -> Dependency | None:
    match = _REQUIREMENT.match(requirement)
    if not match:
        return None
    specifier = match.group(2).strip().strip("()")
    return _make(match.group(1), "pypi", specifier, manifest, pinned=bool(_PINNED.search(specifier)))


def _make(name: str, ecosystem: Ecosystem, specifier: str, manifest: str, *, pinned: bool) -> Dependency:
    specifier = specifier.strip()
    pin = _PINNED.search(specifier)
    version_match = pin or _LOWER_BOUND.search(specifier) or _VERSION.search(specifier)
    name = _normalize(ecosystem, name)
    return Dependency(
        name=name,
        ecosystem=ecosystem,
        specifier=specifier,
        version=version_match.group(1) if version_match else None,
        pinned=pinned,
        manifest=manifest,
    )
