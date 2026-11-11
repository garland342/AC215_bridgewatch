"""Read immutable evaluation documents while preserving their citation URLs.

A snapshot path is relative to its manifest, never to the process working
directory. Hashes cover the original bytes before UTF-8 decoding.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PurePosixPath
from typing import Any


def read_snapshot_bytes(source: dict[str, Any], manifest_path: Path) -> bytes:
    """Load a contained snapshot and fail before ingestion if it was modified."""
    relative = source.get("snapshot_path")
    expected = source.get("sha256")
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise ValueError("snapshot_path must be a nonempty relative POSIX path")
    path = PurePosixPath(relative)
    if path.is_absolute() or ".." in path.parts or re.match(r"^[A-Za-z]:", relative):
        raise ValueError("snapshot_path must stay within the manifest directory")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("Snapshot sha256 must contain 64 lowercase hexadecimal characters")
    base = Path(manifest_path).resolve().parent
    target = (base / relative).resolve()
    if not target.is_relative_to(base):
        raise ValueError("snapshot_path resolves outside the manifest directory")
    data = target.read_bytes()
    actual = hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise ValueError(f"Snapshot hash mismatch for {relative}: expected {expected}, got {actual}")
    return data


def read_snapshot(source: dict[str, Any], manifest_path: Path) -> str:
    """Verify a snapshot's bytes, then decode its Markdown as UTF-8."""
    return read_snapshot_bytes(source, manifest_path).decode("utf-8")


def load_manifest(manifest_path: Path) -> list[dict[str, Any]]:
    """Load and validate all frozen sources before any remote side effects."""
    sources = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    if not isinstance(sources, list) or not sources:
        raise ValueError("A snapshot manifest must be a nonempty list")
    seen: set[str] = set()
    for source in sources:
        if not isinstance(source, dict):
            raise ValueError("Every snapshot manifest entry must be an object")
        for key in ("source_uri", "provider", "title"):
            if not isinstance(source.get(key), str) or not source[key].strip():
                raise ValueError(f"Every snapshot needs a nonempty {key}")
        if source.get("source_type") not in {"internal", "external"}:
            raise ValueError("source_type must be internal or external")
        if source["source_uri"] in seen:
            raise ValueError(f"Duplicate snapshot source_uri: {source['source_uri']}")
        seen.add(source["source_uri"])
        if not read_snapshot(source, manifest_path).strip():
            raise ValueError(f"Empty snapshot: {source['snapshot_path']}")
    return sources


def corpus_fingerprint(manifest_path: Path) -> str:
    """Identify verified bytes plus source metadata, independent of JSON spacing."""
    sources = load_manifest(manifest_path)
    canonical = json.dumps(sources, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
