"""Read resolved dependencies without importing or executing repository code."""

import json
import os
import re
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from urllib.parse import urlparse


class SecurityError(ValueError):
    """An input or feed cannot be trusted; the scan must not report success."""


def canonical_name(ecosystem: str, name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower() if ecosystem == "PyPI" else name


@dataclass(frozen=True, order=True)
class Dependency:
    repo_id: str
    ecosystem: str
    name: str
    version: str
    lockfile: str

    @property
    def identity(self) -> str:
        return f"{self.ecosystem}:{self.name}"

    @property
    def query_key(self) -> tuple[str, str, str]:
        return self.ecosystem, self.name, self.version

    def to_dict(self) -> dict:
        return asdict(self)


SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".aws", "secrets"}
MAX_LOCK_BYTES = 20 * 1024 * 1024


def inventory(root: Path, repo_id: str) -> list[Dependency]:
    """Conservative superset: includes dev/optional packages and all uv markers.

    Private registries, git dependencies, unsupported lockfiles and unresolved
    manifests are explicit coverage errors, not silently mapped to public names.
    """
    if root.is_symlink() or not root.is_dir():
        raise SecurityError(f"repository root is missing or a symlink: {root}")
    root = root.resolve()
    result: set[Dependency] = set()
    found = False
    for directory, dirs, files in os.walk(root, followlinks=False):
        base = Path(directory)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not (base / d).is_symlink())
        for filename in ("uv.lock", "package-lock.json"):
            if filename not in files:
                continue
            path = base / filename
            if path.is_symlink() or path.stat().st_size > MAX_LOCK_BYTES:
                raise SecurityError(f"unsafe or oversized lockfile: {path}")
            found = True
            relative = path.relative_to(root).as_posix()
            try:
                pairs = _uv(tomllib.loads(path.read_text())) if filename == "uv.lock" else _npm(json.loads(path.read_text()))
                ecosystem = "PyPI" if filename == "uv.lock" else "npm"
                for name, version in pairs:
                    if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
                        raise SecurityError(f"invalid package identity in {relative}")
                    result.add(Dependency(repo_id, ecosystem, canonical_name(ecosystem, name), version, relative))
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                raise SecurityError(f"{relative}: {error}") from error
        # A manifest without a supported lockfile is not an empty safe project.
        if "pyproject.toml" in files and "uv.lock" not in files:
            raise SecurityError(f"{base.relative_to(root)}: pyproject.toml requires uv.lock for security coverage")
        if "package.json" in files and "package-lock.json" not in files:
            # npm workspaces share an ancestor lockfile.
            if not any((parent / "package-lock.json").is_file() for parent in [base, *base.parents] if parent == root or root in parent.parents):
                raise SecurityError(f"{base.relative_to(root)}: package.json requires package-lock.json")
        unsupported = {"poetry.lock", "Pipfile.lock", "yarn.lock", "pnpm-lock.yaml", "requirements.txt"} & set(files)
        if unsupported and not ({"uv.lock", "package-lock.json"} & set(files)):
            raise SecurityError(f"unsupported dependency manifests: {base.relative_to(root)}/{sorted(unsupported)}")
    if not found:
        raise SecurityError(f"no supported lockfiles found in {repo_id}")
    return sorted(result)


def _uv(data: dict) -> list[tuple[str, str]]:
    if data.get("version") != 1 or not isinstance(data.get("package"), list):
        raise SecurityError("expected uv lock format version 1 with packages")
    result = []
    for entry in data["package"]:
        source = entry.get("source", {})
        if "editable" in source or "virtual" in source:
            continue  # Local project/workspace, not a published package.
        registry = source.get("registry", "")
        if urlparse(registry).hostname != "pypi.org":
            raise SecurityError(f"unsupported non-PyPI source for {entry.get('name')}")
        result.append((entry["name"], entry["version"]))
    return result


def _npm(data: dict) -> list[tuple[str, str]]:
    if data.get("lockfileVersion") not in (2, 3) or not isinstance(data.get("packages"), dict):
        raise SecurityError("expected npm lockfileVersion 2 or 3")
    result = []
    for location, entry in data["packages"].items():
        if "node_modules/" not in location or entry.get("link"):
            continue
        name = entry.get("name") or location.rsplit("node_modules/", 1)[1]
        resolved = entry.get("resolved", "")
        if resolved and urlparse(resolved).hostname != "registry.npmjs.org":
            raise SecurityError(f"unsupported non-npm registry source for {name}")
        result.append((name, entry["version"]))
    return result
