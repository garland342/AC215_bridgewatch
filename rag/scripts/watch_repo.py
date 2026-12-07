"""Refresh commit-pinned upstream evidence for dependencies declared by a checkout."""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path, PurePosixPath
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from bridgewatch_rag.dependencies import extract_dependencies

DEFAULT_CATALOG = Path(__file__).resolve().parents[2] / "integrations/github/sources.json"


def fetch(url, *, github_api=False):
    headers = {"User-Agent": "Bridgewatch-repo-watch"}
    if github_api and (token := os.getenv("GITHUB_TOKEN")):
        headers["Authorization"] = f"Bearer {token}"
    with urlopen(Request(url, headers=headers), timeout=30) as response:
        return response.read()


def refresh(repo, catalog, output):
    deps = extract_dependencies(repo)
    sources = json.loads(catalog.read_text())
    output.mkdir(parents=True, exist_ok=True)
    manifest = []
    tracked = set()
    declared = {(d.ecosystem, d.name) for d in deps}
    for source in sources:
        key = (source["ecosystem"], source["name"])
        if key not in declared:
            continue
        repository, path = source["repository"], source["path"]
        if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository) or path.startswith("/") or ".." in PurePosixPath(path).parts:
            raise ValueError(f"Invalid GitHub repository or path in catalog: {source}")
        scope = {}
        if source.get("track", "commits") == "releases":
            release = json.loads(fetch(f"https://api.github.com/repos/{repository}/releases/latest", github_api=True))
            tag = release["tag_name"]
            scope = {"sdk_version": tag.removeprefix("v")}
            commit = json.loads(fetch(f"https://api.github.com/repos/{repository}/commits/{quote(tag, safe='')}", github_api=True))
        elif source.get("track", "commits") == "commits":
            query = urlencode({"path": path, "per_page": 1})
            commits = json.loads(fetch(f"https://api.github.com/repos/{repository}/commits?{query}", github_api=True))
            if not commits:
                raise ValueError(f"No commits found for {repository}/{path}")
            commit = commits[0]
        else:
            raise ValueError("track must be commits or releases")
        sha = commit["sha"]
        if not re.fullmatch("[0-9a-f]{40}", sha):
            raise ValueError("GitHub returned an invalid commit SHA")
        uri = f"https://raw.githubusercontent.com/{repository}/{sha}/{quote(path)}"
        data = fetch(uri)
        digest = hashlib.sha256(data).hexdigest()
        snapshot = digest + PurePosixPath(path).suffix
        (output / snapshot).write_bytes(data)
        manifest.append({**scope, "source_type": "external", "title": f"{repository}: {path}",
                         "document_key": f"{repository}:{path}", "provider": source.get("provider", source["name"]),
                         "packages": [{"ecosystem": key[0], "name": key[1]}], "commit_sha": sha,
                         "committed_at": commit["commit"]["committer"]["date"], "source_uri": uri,
                         "snapshot_path": snapshot, "sha256": digest})
        tracked.add(key)
    report = {"declared_dependencies": len(deps), "covered_dependencies": len(tracked),
              "unmonitored": [{"ecosystem": eco, "name": name} for eco, name in sorted(declared - tracked)],
              "documents": len(manifest)}
    for filename, data in (("manifest.json", manifest), ("coverage.json", report)):
        temp = output / (filename + ".tmp")
        temp.write_text(json.dumps(data, indent=2) + "\n")
        temp.replace(output / filename)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    print(json.dumps(refresh(args.repo, args.catalog, args.output), indent=2))


if __name__ == "__main__":
    main()
