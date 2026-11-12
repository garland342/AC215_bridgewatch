"""Static manifest fallback: exact declared pins only, never dependency resolution."""

import json
import re
import shlex
import tomllib
from pathlib import Path

from packaging.requirements import Requirement, InvalidRequirement
from packaging.version import Version, InvalidVersion
from semantic_version import Version as NpmVersion

from bridgewatch_monitor.security.inventory import Dependency, SecurityError, MAX_LOCK_BYTES, canonical_name


class ManifestReader:
    def __init__(self, root: Path, repo_id: str):
        self.root, self.repo_id = root, repo_id
        self.dependencies = set()
        self.files = {}
        self.issues = []
        self.blocked_requirements = set()
        self.blocked_scopes = {"PyPI": set(), "npm": set()}

    def relative(self, path):
        # Do not expose absolute host paths or credential-bearing include URLs.
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return "<outside repository>"

    def issue(self, path, reason, package=None, requirement=None):
        item = {"file": self.relative(path), "reason": reason}
        if package:
            item["package"] = package
        if requirement:
            item["requirement"] = requirement
        if item not in self.issues:
            self.issues.append(item)

    def read(self, path, kind="manifest"):
        if (not path.resolve().is_relative_to(self.root) or path.is_symlink()
                or any(p.is_symlink() for p in path.parents)
                or not path.is_file() or path.stat().st_size > MAX_LOCK_BYTES):
            raise SecurityError("unsafe, missing, or oversized dependency file")
        relative = self.relative(path.resolve())
        if len(self.files) >= 500 and relative not in self.files:
            raise SecurityError("too many dependency files")
        # A file included as both a requirement and constraint is still a manifest.
        if relative not in self.files or kind != "constraint":
            self.files[relative] = {"path": relative, "kind": kind}
        return path.read_text(encoding="utf-8-sig")

    def partial(self, path):
        self.issue(path, "manifest-only coverage: transitive dependencies are not resolved; provide a supported lockfile")

    def add(self, path, ecosystem, name, version):
        if ecosystem == "PyPI" and path.resolve() in self.blocked_requirements:
            return
        if self.files.get(self.relative(path.resolve()), {}).get("kind") != "lockfile":
            if any(path.resolve().is_relative_to(p) for p in self.blocked_scopes[ecosystem]):
                return
        self.dependencies.add(Dependency(self.repo_id, ecosystem, canonical_name(ecosystem, name),
                                         version, self.relative(path.resolve())))

    def block_scope(self, directory, ecosystem):
        self.blocked_scopes[ecosystem].add(directory)
        self.dependencies = {d for d in self.dependencies if not (
            d.ecosystem == ecosystem and (self.root / d.lockfile).is_relative_to(directory)
            and self.files.get(d.lockfile, {}).get("kind") != "lockfile")}

    def python_pin(self, path, text, constraints=()):
        try:
            req = Requirement(text)
        except (InvalidRequirement, TypeError):
            self.issue(path, "unsupported Python requirement syntax")
            return
        if req.url:
            self.issue(path, "URL/path/VCS dependencies require a resolved public-registry lock", req.name)
            return
        specs = [req.specifier, *(c.specifier for c in constraints
                                if canonical_name("PyPI", c.name) == canonical_name("PyPI", req.name))]
        pins = {s.version for spec in specs for s in spec if s.operator == "==" and "*" not in s.version}
        if len(pins) == 1:
            pinned = next(iter(pins))
            try:
                Version(pinned)
                if all(spec.contains(pinned, prereleases=True) for spec in specs):
                    self.add(path, "PyPI", req.name, pinned)
                    return
            except InvalidVersion:
                pass
        self.issue(path, "version is unpinned, conflicting, or a range; no version was guessed",
                   canonical_name("PyPI", req.name), str(req.specifier))

    def requirements(self, path):
        requirements, constraints, blocked = [], [], False
        visited = set()
        processed = set()

        def visit(current, constraint=False, stack=()):
            nonlocal blocked
            if current.resolve() in stack or len(stack) >= 20:
                self.issue(current, "cyclic or excessively nested requirements include")
                blocked = True
                return
            key = (current.resolve(), constraint)
            if key in processed:
                return
            processed.add(key)
            try:
                raw = self.read(current, "constraint" if constraint else "manifest")
                visited.add(current.resolve())
            except (OSError, ValueError):
                self.issue(current, "unsafe, missing, or oversized requirements include")
                blocked = True
                return
            # pip joins continuation lines before stripping comments.
            raw = re.sub(r"\\\r?\n", "", raw)
            for line in raw.splitlines():
                line = re.sub(r"\s+#.*$", "", line).strip()
                if not line or line.startswith("#"):
                    continue
                include = re.match(r"^(--requirement|--constraint)(?:=|\s+)(.+)$|^(-r|-c)\s*(.+)$", line)
                if include:
                    option, target = (include[1], include[2]) if include[1] else (include[3], include[4])
                    try:
                        parts = shlex.split(target)
                        if len(parts) != 1 or ":" in parts[0] or "$" in parts[0] or Path(parts[0]).is_absolute():
                            raise ValueError()
                        visit(current.parent / parts[0], constraint or option in ("-c", "--constraint"),
                              (*stack, current.resolve()))
                    except ValueError:
                        self.issue(current, "requirements includes must be local repository files")
                        blocked = True
                    continue
                if line == "--require-hashes":
                    continue
                if line.startswith("-"):
                    # Options may change the registry/source for every requirement.
                    self.issue(current, "unsupported pip option; public-registry matching disabled for this requirements tree")
                    blocked = True
                    continue
                line = re.sub(r"\s+--hash(?:=|\s+)\S+", "", line)
                if "$" in line:
                    self.issue(current, "environment-variable requirements are not expanded")
                    blocked = True
                    continue
                if constraint:
                    try:
                        req = Requirement(line)
                        if req.url or req.marker or req.extras:
                            raise ValueError()
                        constraints.append(req)
                    except ValueError:
                        self.issue(current, "unsupported constraint; requirements cannot be safely matched")
                        blocked = True
                else:
                    requirements.append((current, line))

        self.partial(path)
        visit(path)
        if blocked:
            self.blocked_requirements.update(visited)
            self.dependencies = {d for d in self.dependencies
                                 if d.ecosystem != "PyPI" or (self.root / d.lockfile) not in visited}
        else:
            for current, text in requirements:
                self.python_pin(current, text, constraints)

    def pyproject(self, path):
        self.partial(path)
        try:
            data = tomllib.loads(self.read(path))
            project, tools = data.get("project", {}), data.get("tool", {})
            uv = tools.get("uv", {})
            if any(uv.get(k) for k in ("sources", "index", "index-url", "extra-index-url", "find-links", "no-index")) or "poetry" in tools:
                self.issue(path, "custom/tool-specific Python sources are unsupported; public-registry matching disabled")
                self.block_scope(path.parent, "PyPI")
                return
            if any(k in project.get("dynamic", []) for k in ("dependencies", "optional-dependencies")):
                self.issue(path, "dynamic dependencies cannot be inspected without executing project code")
            lists = [project.get("dependencies", []), data.get("build-system", {}).get("requires", [])]
            lists.extend(project.get("optional-dependencies", {}).values())
            groups = data.get("dependency-groups", {})
            processed_groups = set()

            def group(name, stack=()):
                if name in stack or len(stack) >= 20:
                    raise ValueError("cyclic group")
                if name in processed_groups:
                    return
                processed_groups.add(name)
                values = groups[name]
                if not isinstance(values, list):
                    raise ValueError("invalid group")
                for value in values:
                    if isinstance(value, dict) and set(value) == {"include-group"}:
                        yield from group(value["include-group"], (*stack, name))
                    elif isinstance(value, str):
                        yield value
                    else:
                        raise ValueError("invalid group entry")

            for name in groups:
                lists.append(list(group(name)))
            for values in lists:
                if not isinstance(values, list):
                    raise ValueError("invalid requirements list")
                for text in values:
                    self.python_pin(path, text)
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            self.issue(path, "malformed or unsupported pyproject dependency declaration")

    def package_json(self, path):
        self.partial(path)
        try:
            data = json.loads(self.read(path))
            if any((p / ".npmrc").exists() or (p / ".npmrc").is_symlink()
                   for p in (path.parent, *path.parent.parents) if p.is_relative_to(self.root)):
                self.issue(path, ".npmrc may change package sources; provide a resolved public-registry lock")
                return
            if data.get("overrides"):
                self.issue(path, "npm overrides require dependency resolution; public-registry matching disabled")
                self.block_scope(path.parent, "npm")
                return
            sections = {name: data.get(name, {}) for name in (
                "dependencies", "devDependencies", "optionalDependencies", "peerDependencies")}
            for values in sections.values():
                if not isinstance(values, dict):
                    raise ValueError("invalid dependency map")
            # npm's optionalDependencies replace same-name dependencies.
            sections["dependencies"].update(sections.pop("optionalDependencies"))
            for values in sections.values():
                for name, spec in values.items():
                    if not isinstance(spec, str):
                        self.issue(path, "invalid npm dependency declaration", name)
                        continue
                    actual = name
                    if spec.startswith("npm:"):
                        actual, _, spec = spec[4:].rpartition("@")
                    if not re.fullmatch(r"(?:@[a-z0-9._~-]+/)?[a-z0-9._~-]+", actual):
                        self.issue(path, "unsupported npm package name or alias", name)
                        continue
                    try:
                        pinned = str(NpmVersion(spec.strip()))
                    except ValueError:
                        # Do not echo URLs/tokens from arbitrary source specifiers.
                        safe_spec = spec if re.fullmatch(r"[A-Za-z0-9.*+<>=~^| -]{1,200}", spec) else None
                        self.issue(path, "npm range, tag, workspace, URL, or path is unresolved", name, safe_spec)
                        continue
                    self.add(path, "npm", actual, pinned)
        except (OSError, ValueError, TypeError, AttributeError):
            self.issue(path, "malformed package.json dependency declaration")
