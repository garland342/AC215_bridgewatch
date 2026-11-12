"""Copy each monitored source's ``packages`` onto its already-ingested documents.

``monitor/sources.json`` declares which packages a source's releases are
versions of, and the monitor copies them into every new manifest entry, so
newly ingested documents carry them. Documents ingested before that have no
``packages`` in their metadata, and GET /repos/{id}/dependencies cannot see
their versions. This script adds them in place, matching documents by the
``repository`` the monitor recorded.

Re-ingesting the old manifests is not a substitute: ingest.py derives a
document's id from the whole manifest entry, so entries with ``packages``
would become new documents beside the old ones.

Idempotent: documents that already carry the right list are left alone.

    uv run --env-file ../.env python scripts/tag_packages.py --dry-run
    uv run --env-file ../.env python scripts/tag_packages.py
"""

import argparse
import json
import re
from pathlib import Path

from psycopg.types.json import Jsonb

from common import ROOT, TENANT, connect, log

MONITOR_COLLECTION = "upstream-monitor"


def declared_packages(sources_path: Path) -> dict[str, list[dict[str, str]]]:
    """Map each monitored repository to its packages, normalized as the monitor does."""
    packages: dict[str, list[dict[str, str]]] = {}
    for source in json.loads(sources_path.read_text(encoding="utf-8"))["sources"]:
        declared = []
        for package in source.get("packages", []):
            name = package["name"].strip()
            if package["ecosystem"] == "pypi":
                name = re.sub(r"[-_.]+", "-", name).lower()
            declared.append({"ecosystem": package["ecosystem"], "name": name})
        if declared:
            packages[source["repository"]] = declared
    return packages


def main():
    parser = argparse.ArgumentParser(description="Add declared packages to already-ingested monitor documents.")
    parser.add_argument("--sources", type=Path, default=ROOT / "monitor/sources.json", help="The monitor's source registry.")
    parser.add_argument("--repo-id", default=MONITOR_COLLECTION, help="Collection the monitor's manifests were ingested into.")
    parser.add_argument("--dry-run", action="store_true", help="Count the documents that would change; write nothing.")
    args = parser.parse_args()

    packages = declared_packages(args.sources)
    log(f"{len(packages)} monitored repositories declare packages: {sorted(packages)}")
    with connect() as connection:
        for repository, declared in sorted(packages.items()):
            params = {"tenant": TENANT, "repo": args.repo_id, "repository": repository, "packages": Jsonb(declared)}
            where = """tenant_id = %(tenant)s AND repo_id = %(repo)s
                AND metadata->>'repository' = %(repository)s
                AND metadata->'packages' IS DISTINCT FROM %(packages)s"""
            if args.dry_run:
                count = connection.execute(f"SELECT count(*) AS n FROM documents WHERE {where}", params).fetchone()["n"]
                log(f"{repository}: {count} documents would get packages {declared}")
                continue
            updated = connection.execute(
                f"UPDATE documents SET metadata = jsonb_set(metadata, '{{packages}}', %(packages)s) WHERE {where}",
                params,
            ).rowcount
            log(f"{repository}: tagged {updated} documents with packages {declared}")


if __name__ == "__main__":
    main()
