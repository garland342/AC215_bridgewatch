"""GCS adapter for the hosted security worker. The subscriber object is read-only."""

import json
import logging
import tempfile
from pathlib import Path

from bridgewatch_monitor.security.connected import connected_inventories, display_snapshot
from bridgewatch_monitor.security.inventory import SecurityError
from bridgewatch_monitor.security.store import digest

REPORT = "security-report.json"
HEARTBEAT = REPORT + ".heartbeat.json"


def read_state(name, store):
    from google.cloud import storage

    try:
        bucket = storage.Client().bucket(name)
        roster = bucket.blob("subscribers.json").download_as_bytes(timeout=30)
    except Exception as error:
        raise SecurityError("Cannot download GitHub subscriptions") from error
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "subscribers.json"
        path.write_bytes(roster)
        return bucket, connected_inventories(path, store)


def snapshot_id(report):
    # Only ignore times which the reader can reconstruct from this scan.
    checked = report["checked_at"]
    repos = [{**row, "checked_at": None if row["checked_at"] == checked else row["checked_at"]}
             for row in report["repositories"]]
    feeds = [{**feed, "last_success_at": None}
             if feed["status"] == "ok" and feed["last_success_at"] == checked else feed
             for feed in report["feeds"]]
    return digest({**report, "checked_at": None, "repositories": repos, "feeds": feeds})


def publish(bucket, store, *, drafts=None):
    report = display_snapshot(store)
    if drafts is not None:
        from bridgewatch_monitor.security.remediation import sync
        try:
            repos, client, evidence, config = drafts
            sync(bucket, report, repos, client, store, evidence, config)
        except Exception as error:
            # Keep monitoring available when the PR handoff is unavailable.
            logging.warning("Security outbox unavailable (%s)", type(error).__name__)
            report = display_snapshot(store)
    signature = snapshot_id(report)
    try:
        current = bucket.get_blob(REPORT, timeout=30)
        if current is None or (current.metadata or {}).get("snapshot_id") != signature:
            report["snapshot_id"] = signature
            blob = bucket.blob(REPORT)
            blob.metadata = {"snapshot_id": signature}
            blob.upload_from_string(json.dumps(report), content_type="application/json", timeout=30,
                                    if_generation_match=current.generation if current else 0)
        else:
            heartbeat = {"snapshot_id": signature, "checked_at": report["checked_at"]}
            bucket.blob(HEARTBEAT).upload_from_string(json.dumps(heartbeat), content_type="application/json", timeout=30)
    except Exception as error:
        raise SecurityError("Cannot publish security report") from error
