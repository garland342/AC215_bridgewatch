"""Materialize immutable, hash-verified release inputs for the Kubernetes RAG image."""
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "data/rag-stress"
OUT = ROOT / "rag/.k8s-corpus"


def read(source):
    if revision := source.get("git_revision"):
        return subprocess.check_output(["git", "show", f"{revision}:{source['source_uri']}"], cwd=ROOT)
    with urlopen(Request(source["source_uri"], headers={"User-Agent": "BridgeWatch"}), timeout=60) as response:
        return response.read()


def main():
    OUT.mkdir(exist_ok=True)
    catalog = []
    for package in json.loads((DATA / "upstreams.json").read_text()):
        name = package["name"]
        catalog.append({**package["document"], "title": name, "provider": name,
                        "packages": [{"name": name, "ecosystem": package["ecosystem"]}],
                        "commit_sha": package["commit_sha"], "sdk_version": package["ref"].removeprefix("v")})
    for doc in json.loads((DATA / "additional.json").read_text()):
        catalog.append({**doc, "title": doc["name"], "provider": doc.get("provider", doc["name"])})
    names = {}
    for doc in catalog:
        uri = doc["source_uri"]
        doc["source_type"] = "external" if uri.startswith("https://") else "internal"
        data = read(doc)
        if hashlib.sha256(data).hexdigest() != doc["sha256"]:
            raise ValueError(f"Source bytes changed: {uri}")
        doc["snapshot_path"] = doc["sha256"]
        (OUT / doc["snapshot_path"]).write_bytes(data)
        names[doc["title"]] = uri
    demo_dir = ROOT / "data/demo-docs"
    for doc in json.loads((demo_dir / "manifest.json").read_text()):
        shutil.copyfile(demo_dir / doc["snapshot_path"], OUT / doc["snapshot_path"])
        catalog.append(doc)
    questions = []
    for line in (DATA / "questions.jsonl").read_text().splitlines():
        q = json.loads(line)
        q["expected_evidence"] = [{"source_uri": names[name], "contains": anchors}
                                  for name, anchors in q.pop("evidence").items()]
        questions.append(q)
    for name, value in [("manifest", catalog), ("questions", questions)]:
        (OUT / f"{name}.json").write_text(json.dumps(value, indent=2) + "\n")


if __name__ == "__main__":
    main()
