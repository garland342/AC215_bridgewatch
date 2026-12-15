"""Supplement the inventory with SPDX 2.x or CycloneDX JSON and retain a private BOM."""

import json
from urllib.parse import quote, unquote

from bridgewatch_monitor.security.inventory import Dependency, SecurityError, canonical_name
from bridgewatch_monitor.security.locks import valid_package

BOM_NAMES = {"sbom.json", "bom.json", "cyclonedx.json", "spdx.json", "sbom.spdx.json", "sbom.cdx.json"}


def is_bom(filename: str) -> bool:
    name = filename.lower()
    return name in BOM_NAMES or name.endswith((".spdx.json", ".cdx.json", ".cyclonedx.json", ".sbom.json"))


def parse_bom(document: dict, repo: str, location: str) -> list[Dependency]:
    if not isinstance(document, dict):
        raise SecurityError("Invalid SBOM")
    doc = document.get("sbom", document)
    if doc.get("bomFormat") == "CycloneDX":
        items = list(doc["components"])
        purls = []
        while items:
            item = items.pop()
            items.extend(item.get("components", []))
            purls.append(item.get("purl"))
    elif str(doc.get("spdxVersion", "")).startswith("SPDX-2."):
        purls = [ref.get("referenceLocator") for item in doc["packages"] for ref in item.get("externalRefs", [])
                 if ref.get("referenceType") == "purl"]
    else:
        raise SecurityError("Unsupported SBOM format")
    results = set()
    for purl in purls:
        if not isinstance(purl, str) or "?" in purl or "#" in purl:
            continue
        kind, _, value = purl.partition("/")
        ecosystem = {"pkg:pypi": "PyPI", "pkg:npm": "npm"}.get(kind)
        name, _, version = value.rpartition("@")
        name, version = unquote(name), unquote(version)
        if ecosystem and valid_package(ecosystem, name, version):
            results.add(Dependency(repo, ecosystem, canonical_name(ecosystem, name), version, location, "sbom"))
    if not results:
        raise SecurityError("No supported versioned package identifiers in SBOM")
    return sorted(results)


def read_bom(reader, path):
    try:
        components = parse_bom(json.loads(reader.read(path, "sbom")), reader.repo_id, reader.relative(path))
        reader.dependencies.update(components)
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        reader.issue(path, "SBOM unreadable or missing supported exact package identifiers")


def supplement(result, items):
    """A repository graph does not identify a running build. Keep stronger evidence."""
    known = {dep.query_key for dep in result.dependencies if dep.basis != "sbom"}
    by_version = {dep.query_key: dep for dep in [*items, *result.dependencies]
                  if dep.basis == "sbom" and dep.query_key not in known}
    result.dependencies = sorted([d for d in result.dependencies if d.basis != "sbom"] + list(by_version.values()))


def cyclonedx(result):
    """A minimal component inventory, with provenance and unresolved declarations."""
    kinds = {f["path"]: f["kind"] for f in result.files}
    components = []
    for dep in [*result.dependencies, *result.declarations]:
        kind = "pypi" if dep.ecosystem == "PyPI" else "npm"
        basis = dep.basis or ("resolved" if kinds.get(dep.lockfile) == "lockfile" else "declared")
        component = {"type": "library", "name": dep.name, "properties": [
            {"name": "bridgewatch:evidence", "value": basis},
            {"name": "bridgewatch:source", "value": dep.lockfile},
        ]}
        purl = f"pkg:{kind}/{quote(dep.name)}"
        if basis in {"range", "unpinned", "unsupported"}:
            component["properties"].append({"name": "bridgewatch:constraint", "value": dep.version})
        else:
            component["version"] = dep.version
            purl += "@" + quote(dep.version)
        component["purl"] = purl
        components.append(component)
    return {"bomFormat": "CycloneDX", "specVersion": "1.6", "version": 1,
            "metadata": {"properties": [{"name": "bridgewatch:source-commit", "value": result.commit}]},
            "components": components}
