"""Static lock readers. Only components from public package registries are eligible."""

import json
import re
import tomllib
from urllib.parse import urlparse

import yaml
from packaging.version import Version
from semantic_version import Version as SemVer

from bridgewatch_monitor.security.inventory import SecurityError

PYTHON_LOCKS = {"uv.lock", "poetry.lock", "Pipfile.lock"}
JS_LOCKS = {"package-lock.json", "yarn.lock", "pnpm-lock.yaml"}


def valid_package(ecosystem, name, value):
    if not isinstance(name, str) or not isinstance(value, str) or len(value) > 200 or len(name) > 214:
        return False
    try:
        if ecosystem == "PyPI":
            Version(value)
            return bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name))
        SemVer(value)
        return bool(re.fullmatch(r"(?:@[a-z0-9._~-]+/)?[a-z0-9._~-]+", name))
    except ValueError:
        return False


def _registry(url, hosts):
    if url:
        parsed = urlparse(url)
        if parsed.scheme != "https" or parsed.hostname not in hosts or parsed.username is not None:
            raise SecurityError("unsupported registry or dependency source")


def _python(filename, raw):
    if filename == "poetry.lock":
        data = tomllib.loads(raw)
        for item in data["package"]:
            source = item.get("source", {})
            if source and source.get("type") != "legacy":
                raise SecurityError("unsupported Poetry package source")
            _registry(source.get("url"), {"pypi.org"})
            yield item["name"], item["version"]
    else:
        data = json.loads(raw)
        sources = data["_meta"]["sources"]
        if not sources:
            raise SecurityError("missing Pipenv source")
        for source in sources:
            if not source.get("url"):
                raise SecurityError("missing Pipenv registry")
            _registry(source["url"], {"pypi.org"})
        for section in ("default", "develop"):
            for name, item in data[section].items():
                if any(k in item for k in ("git", "path", "file", "url")) or not item["version"].startswith("=="):
                    raise SecurityError("unsupported Pipenv package source or version")
                yield name, item["version"][2:]


class _LockLoader(yaml.BaseLoader):
    """Read strings and collections only. Lockfiles do not need YAML aliases."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise SecurityError("YAML aliases are unsupported in lockfiles")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        result = super().construct_mapping(node, deep)
        if len(result) != len(node.value):
            raise SecurityError("duplicate YAML lockfile key")
        return result


def _javascript(filename, raw):
    if filename == "yarn.lock" and "# yarn lockfile v1" in raw.splitlines()[:5]:
        for block in re.split(r"\n\s*\n", raw.strip()):
            if block.startswith("#"):
                continue
            selector = block.splitlines()[0].lstrip('"')
            version = re.search(r'^  version "([^"]+)"', block, re.M)
            resolved = re.search(r'^  resolved "([^"]+)"', block, re.M)
            if not version or not resolved:
                raise SecurityError("unsupported Yarn classic entry")
            _registry(resolved[1], {"registry.yarnpkg.com", "registry.npmjs.org"})
            name = selector[:selector.index("@", 1)]
            if "@npm:" in selector:
                name = selector.split("@npm:", 1)[1].split(",", 1)[0].rsplit("@", 1)[0]
            yield name, version[1]
        return
    data = yaml.load(raw, Loader=_LockLoader)
    if filename == "yarn.lock":
        if "__metadata" not in data:
            raise SecurityError("unrecognized Yarn lockfile")
        for key, item in data.items():
            if key == "__metadata":
                continue
            resolution = item["resolution"]
            if "@workspace:" in resolution:
                continue
            name, sep, value = resolution.partition("@npm:")
            if not sep or value != item["version"]:
                raise SecurityError("unsupported Yarn package resolution")
            yield name, value
        return
    if data["lockfileVersion"].split(".")[0] not in ("6", "9"):
        raise SecurityError("unsupported pnpm lockfile version")
    for key, item in data["packages"].items():
        resolution = item["resolution"]
        if any(k in resolution for k in ("directory", "repo", "type")):
            raise SecurityError("unsupported pnpm source")
        _registry(resolution.get("tarball"), {"registry.npmjs.org"})
        name, _, value = key.lstrip("/").split("(", 1)[0].rpartition("@")
        yield name, value


def parse_lock(filename, raw):
    try:
        pairs = list(_python(filename, raw) if filename in PYTHON_LOCKS else _javascript(filename, raw))
        ecosystem = "PyPI" if filename in PYTHON_LOCKS else "npm"
        if not pairs or not all(valid_package(ecosystem, *pair) for pair in pairs):
            raise SecurityError("missing or invalid locked package versions")
        return pairs
    except (yaml.YAMLError, RecursionError, IndexError) as error:
        raise SecurityError("invalid dependency lockfile") from error
