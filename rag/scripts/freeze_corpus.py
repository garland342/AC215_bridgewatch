"""Create a new hash-verified local corpus from the existing source manifest.

This is an explicit data refresh command. Normal ingestion/evaluation reads the
saved files and never refetches their upstream URLs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from urllib.request import Request, urlopen

from bridgewatch_rag.documents import FORMATS, source_format
from bridgewatch_rag.snapshots import corpus_fingerprint

ROOT = Path(__file__).resolve().parents[2]


def freeze_corpus(sources_path: Path, output: Path) -> dict:
    """Fetch all inputs first and save a new corpus directory without overwrites."""
    sources = json.loads(sources_path.read_text(encoding="utf-8"))
    if not isinstance(sources, list) or not sources:
        raise ValueError("Source manifest must be a nonempty list")
    if output.exists():
        raise FileExistsError(f"{output} already exists; choose a new directory for a corpus refresh")
    frozen = []
    for index, source in enumerate(sources, start=1):
        fmt = source_format(source)
        if fmt not in FORMATS:
            raise ValueError(f"Unsupported document format: {fmt}")
        if source["source_type"] == "external":
            request = Request(source["source_uri"], headers={"User-Agent": "Bridgewatch-corpus-freeze/0.1"})
            with urlopen(request, timeout=30) as response:
                data = response.read()
        elif source["source_type"] == "internal":
            data = (ROOT / source["source_uri"]).read_bytes()
        else:
            raise ValueError("source_type must be internal or external")
        if not data.decode("utf-8").strip():
            raise ValueError(f"Empty source: {source['source_uri']}")
        slug = re.sub(r"[^a-z0-9]+", "-", source["title"].lower()).strip("-")
        entry = {
            **source,
            "snapshot_path": f"{index:02d}-{slug}.{FORMATS[fmt][0]}",
            "sha256": hashlib.sha256(data).hexdigest(),
        }
        frozen.append((entry, data))
    output.mkdir(parents=True)
    for source, data in frozen:
        (output / source["snapshot_path"]).write_bytes(data)
    manifest_path = output / "manifest.json"
    manifest_path.write_text(json.dumps([source for source, _ in frozen], indent=2) + "\n", encoding="utf-8")
    report = {
        "frozen_at": datetime.now(UTC).isoformat(),
        "source_manifest_sha256": hashlib.sha256(sources_path.read_bytes()).hexdigest(),
        "corpus_sha256": corpus_fingerprint(manifest_path),
        "documents": len(frozen),
        "bytes": sum(len(data) for _, data in frozen),
    }
    (output / "freeze.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", type=Path, default=ROOT / "docs/sources.json")
    parser.add_argument("--output", type=Path, default=ROOT / "data/rag-eval/corpus")
    args = parser.parse_args()
    print(json.dumps(freeze_corpus(args.sources, args.output), indent=2))


if __name__ == "__main__":
    main()
