"""Read resolved dependencies without importing or executing repository code."""

import json
import os
import re
import tomllib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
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
    basis: str = ""

    @property
    def identity(self) -> str:
        return f"{self.ecosystem}:{self.name}"

    @property
    def query_key(self) -> tuple[str, str, str]:
        return self.ecosystem, self.name, self.version

    def to_dict(self) -> dict:
        # Keep pre-existing exact inventory digests and event identities stable.
        row = asdict(self)
        if not self.basis:
            del row["basis"]
        return row


SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".aws", "secrets"}
MAX_LOCK_BYTES = 20 * 1024 * 1024


@dataclass
class InventoryResult:
    dependencies: list[Dependency]
    files: list[dict]
    issues: list[dict]
    declarations: list[Dependency] = field(default_factory=list)
    public: bool = False
    commit: str = ""
    incompatible_python: list[str] = field(default_factory=list)
    # Private worker evidence. Never included in the public snapshot.
    direct: list[dict] = field(default_factory=list)
    integrations: list[str] = field(default_factory=list)


def inventory(root: Path, repo_id: str) -> list[Dependency]:
    """Strict inventory for callers requiring complete resolved coverage."""
    result = read_inventory(root, repo_id)
    if result.issues:
        raise SecurityError("; ".join(f"{i['file']}: {i['reason']}" for i in result.issues))
    return result.dependencies


def read_inventory(root: Path, repo_id: str, *, load_include: Callable[[Path], None] | None = None) -> InventoryResult:
    """Prefer resolved locks; preserve usable manifest pins with explicit gaps."""
    from bridgewatch_monitor.security.locks import JS_LOCKS, PYTHON_LOCKS, parse_lock
    from bridgewatch_monitor.security.manifests import ManifestReader
    from bridgewatch_monitor.security.sbom import is_bom, read_bom, supplement

    if root.is_symlink() or not root.is_dir():
        raise SecurityError(f"repository root is missing or a symlink: {root}")
    root = root.resolve()
    reader = ManifestReader(root, repo_id, load_include=load_include)
    directories = []
    locks = {}
    for directory, dirs, files in os.walk(root, followlinks=False):
        base = Path(directory)
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not (base / d).is_symlink())
        directories.append((base, set(files)))
        for filename in sorted(PYTHON_LOCKS | JS_LOCKS):
            if filename not in files:
                continue
            path = base / filename
            try:
                raw = reader.read(path, "lockfile")
                data = {}
                if filename == "uv.lock":
                    data = tomllib.loads(raw)
                    pairs = _uv(data)
                elif filename == "package-lock.json":
                    data = json.loads(raw)
                    pairs = _npm(data)
                else:
                    pairs = parse_lock(filename, raw)
                ecosystem = "PyPI" if filename in PYTHON_LOCKS else "npm"
                for name, version in pairs:
                    if not isinstance(name, str) or not name or not isinstance(version, str) or not version:
                        raise SecurityError("invalid package identity")
                    reader.add(path, ecosystem, name, version)
                locks[path] = data
            except SecurityError as error:
                reader.issue(path, str(error))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                reader.issue(path, "unsafe, malformed, oversized, or unsupported lockfile/source")

    def covered(base, filename):
        # An adjacent lock takes precedence even if malformed; never hide its failure.
        if (base / filename).exists() or (base / filename).is_symlink():
            path = base / filename
            if path not in locks and not any(i["file"] == reader.relative(path) for i in reader.issues):
                reader.issue(path, "supported lockfile is not a readable regular file")
            return True
        for ancestor in base.parents:
            if not ancestor.is_relative_to(root):
                break
            data = locks.get(ancestor / filename)
            if data is None:
                continue
            relative = base.relative_to(ancestor).as_posix()
            if filename == "package-lock.json" and relative in data.get("packages", {}):
                return True
            if filename == "uv.lock" and any(
                p.get("source", {}).get(k) == relative
                for p in data.get("package", []) for k in ("editable", "virtual")
            ):
                return True
        return False

    for base, files in directories:
        for filename in sorted(filter(is_bom, files)):
            read_bom(reader, base / filename)
        if not any(covered(base, name) for name in PYTHON_LOCKS):
            if "pyproject.toml" in files:
                reader.pyproject(base / "pyproject.toml")
            for name in sorted(files):
                if name.startswith("requirements") and name.endswith(".txt"):
                    reader.requirements(base / name)
        if not any(covered(base, name) for name in JS_LOCKS):
            if "package.json" in files:
                reader.package_json(base / "package.json")
    if not reader.files and not reader.issues:
        reader.issue(root, "no supported dependency files found")
    if any(d.basis == "sbom" for d in reader.dependencies) and not any(
        f["kind"] != "sbom" for f in reader.files.values()
    ):
        reader.issue(root, "SBOM-only inventory, build and deployment not verified")
    result = InventoryResult(sorted(reader.dependencies),
                           sorted(reader.files.values(), key=lambda f: f["path"]), reader.issues, sorted(reader.declarations))
    result.incompatible_python = [reader.relative(directory) for directory in reader.incompatible_python]
    supplement(result, [])
    return result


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
