"""Build pin-only changes and check resolution without executing repository code."""

import json
import re
import subprocess
import tempfile
import tomllib
from pathlib import Path

import httpx
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

from bridgewatch_agent.edits import LOCK_FILES, ProposedChanges, _editable


def require(condition):
    if not condition:
        raise ValueError("Security upgrade needs manual review")


def _python_dependencies(doc):
    project = doc["project"]
    require(not project.get("dynamic") and not doc.get("tool", {}).get("uv") and not doc.get("tool", {}).get("poetry"))
    groups = [
        project.get("dependencies", []),
        *project.get("optional-dependencies", {}).values(),
        *doc.get("dependency-groups", {}).values(),
    ]
    return [Requirement(item) for group in groups for item in group]


def _requirements(text):
    return [Requirement(line.split("#", 1)[0].strip()) for line in text.splitlines() if line.split("#", 1)[0].strip()]


def replace_pin(path, text, job):
    """Check the parsed declaration both before and after a single, minimal replacement."""
    name, old, new = job["package"], job["old"], job["target"]
    if job["ecosystem"] == "npm":
        require(path.name == "package.json")
        data = json.loads(text)
        groups = [
            data.get(k, {}) for k in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies")
        ]
        matches = [group for group in groups if name in group]
        require(len(matches) == 1 and matches[0][name] == old)
        pattern = rf'("{re.escape(name)}"\s*:\s*"){re.escape(old)}"'
        updated, count = re.subn(pattern, lambda m: m[1] + new + '"', text)
        matches[0][name] = new
        require(count == 1 and json.loads(updated) == data)
        return updated

    project = path.name == "pyproject.toml"
    require(project or path.match("requirements*.txt"))

    def parse(raw):
        return _python_dependencies(tomllib.loads(raw)) if project else _requirements(raw)

    before = parse(text)
    matches = [r for r in before if canonicalize_name(r.name) == name]
    require(len(matches) == 1 and str(matches[0].specifier) == "==" + old and not matches[0].marker)
    pattern = (
        rf"(?i)(?<![\w.-])({re.escape(matches[0].name)}(?:\[[\w., -]+\])?[ \t]*==[ \t]*){re.escape(old)}(?![\w.+-])"
    )
    updated, count = re.subn(pattern, lambda m: m[1] + new, text)
    after = parse(updated)
    require(
        count == 1
        and len(before) == len(after)
        and any(canonicalize_name(r.name) == name and str(r.specifier) == "==" + new for r in after)
    )
    return updated


def _run(work, *args):
    # Only a temporary copy of vetted dependency inputs is present. No project
    # scripts, credentials, user configuration, source builds or installs.
    return subprocess.run(
        args,
        cwd=work,
        env={"HOME": str(work), "PATH": "/usr/local/bin:/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0"},
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout


def _npm_data(data, public_names):
    require(not any(data.get(k) for k in ("workspaces", "overrides", "resolutions", "bundleDependencies")))
    for key in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies"):
        for name, spec in data.get(key, {}).items():
            require(public_names is None or name in public_names)
            require(
                re.fullmatch(r"(?:@[a-z0-9._~-]+/)?[a-z0-9._~-]+", name) and re.fullmatch(r"[0-9.*xX~^<>=| -]+", spec)
            )


def _npm_versions(raw):
    lock = json.loads(raw)
    require(lock["lockfileVersion"] in (2, 3))
    values = set()
    for path, entry in lock["packages"].items():
        if not path:
            continue
        require(
            path.startswith("node_modules/")
            and not entry.get("link")
            and entry.get("resolved", "").startswith("https://registry.npmjs.org/")
        )
        values.add((entry.get("name") or path.rsplit("node_modules/", 1)[-1], entry["version"]))
    return values


def _uv_versions(raw):
    values = set()
    for entry in tomllib.loads(raw)["package"]:
        source = entry["source"]
        if source in ({"editable": "."}, {"virtual": "."}):
            continue
        require(source == {"registry": "https://pypi.org/simple"})
        for artifact in [*entry.get("wheels", []), entry.get("sdist", {})]:
            if artifact.get("url"):
                require(artifact["url"].startswith("https://files.pythonhosted.org/"))
        values.add((canonicalize_name(entry["name"]), entry["version"]))
    return values


def resolve(work, path, text, lock, job, public_names):
    """Return generated lock text and newly resolved versions for an OSV check."""
    require(not lock or lock.stat().st_size <= 5_000_000)
    original = lock.read_text() if lock else None
    if job["ecosystem"] == "npm":
        data = json.loads(text)
        _npm_data(data, public_names)
        previous = _npm_versions(original) if original else set()
        if original:
            (work / lock.name).write_text(original)
        # Exclude scripts, local config and private project metadata.
        clean = {
            k: data[k]
            for k in (
                "name",
                "version",
                "dependencies",
                "devDependencies",
                "optionalDependencies",
                "peerDependencies",
                "engines",
            )
            if k in data
        }
        (work / "package.json").write_text(json.dumps(clean))
        _run(
            work,
            "npm",
            "install",
            "--package-lock-only",
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            "--strict-peer-deps",
            "--registry=https://registry.npmjs.org/",
        )
        generated = (work / "package-lock.json").read_text()
        versions = _npm_versions(generated)
        require(json.loads(generated)["packages"]["node_modules/" + job["package"]]["version"] == job["target"])
    else:
        project = path.name == "pyproject.toml"
        deps = _python_dependencies(tomllib.loads(text)) if project else _requirements(text)
        require(
            all(not dep.url and (public_names is None or canonicalize_name(dep.name) in public_names) for dep in deps)
        )
        options = ("--no-build", "--no-config", "--no-python-downloads", "--no-cache")
        if lock:
            require(project)
            previous = _uv_versions(original)
            (work / "pyproject.toml").write_text(text)
            (work / "uv.lock").write_text(original)
            _run(work, "uv", "lock", *options)
            generated = (work / "uv.lock").read_text()
            versions = _uv_versions(generated)
        else:
            previous, generated = set(), None
            (work / "requirements.in").write_text("\n".join(str(dep) for dep in deps))
            output = _run(work, "uv", "pip", "compile", "requirements.in", "--no-annotate", "--no-header", *options)
            versions = {(canonicalize_name(dep.name), str(dep.specifier)[2:]) for dep in _requirements(output)}
    require((job["package"], job["target"]) in versions and (job["package"], job["old"]) not in versions)
    return generated, versions - previous


def clean_versions(ecosystem, versions):
    require(0 < len(versions) <= 500)
    values = sorted(versions)
    for i in range(0, len(values), 100):
        queries = [{"package": {"ecosystem": ecosystem, "name": n}, "version": v} for n, v in values[i : i + 100]]
        response = httpx.post("https://api.osv.dev/v1/querybatch", json={"queries": queries}, timeout=15)
        response.raise_for_status()
        answers = response.json()["results"]
        require(
            isinstance(answers, list)
            and len(answers) == len(queries)
            and all(row == {} or row == {"vulns": []} for row in answers)
        )


def prepare(root: Path, job: dict, public_names: set | None) -> ProposedChanges:
    changes = ProposedChanges()
    check = set()
    for relative in job["paths"]:
        path = _editable(root, relative)
        require(path.stat().st_size <= 1024 * 1024 and path.relative_to(root).as_posix() == relative)
        original = path.read_bytes().decode()
        updated = replace_pin(path, original, job)
        npm = job["ecosystem"] == "npm"
        family = (
            {"package-lock.json", "pnpm-lock.yaml", "yarn.lock"}
            if npm
            else LOCK_FILES - {"package-lock.json", "pnpm-lock.yaml", "yarn.lock"}
        )
        locks = []
        for parent in path.parents:
            if not parent.is_relative_to(root):
                break
            if npm:
                require(not (parent / ".npmrc").exists() and not (parent / ".npmrc").is_symlink())
                require(not (parent / "npm-shrinkwrap.json").exists())
            for filename in family:
                file = parent / filename
                if file.exists() or file.is_symlink():
                    require(parent == path.parent and filename in ("uv.lock", "package-lock.json"))
                    locks.append(_editable(root, str(file.relative_to(root))))
        require(len(locks) <= 1)
        lock = locks[0] if locks else None
        with tempfile.TemporaryDirectory() as directory:
            generated, versions = resolve(Path(directory), path, updated, lock, job, public_names)
        check.update(versions)
        files = [(path, updated)]
        if lock:
            files.append((lock, generated))
        for file, contents in files:
            key = file.relative_to(root).as_posix()
            require(contents and key not in changes.files and len(contents) <= 5_000_000)
            changes.files[key] = contents
            changes.originals[key] = file.read_bytes().decode()
            changes.modes[key] = "100755" if file.stat().st_mode & 0o111 else "100644"
    clean_versions(job["ecosystem"], check)
    return changes
