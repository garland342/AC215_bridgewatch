"""Transactional security snapshots and an append-only scheduler outbox."""

import hashlib
import json
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path


def digest(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class SecurityEvent:
    event_id: str
    repo_id: str
    detected_at: str
    kind: str
    payload: dict


class SecurityStore:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(directory / "security.sqlite3", timeout=30)
        # The API reads this database through a read-only volume. WAL readers
        # need writable sidecar files after the last writer closes; rollback
        # journaling allows read-only access between scans and worker restarts.
        # Report reads are short and writes remain protected by transactions.
        self.db.execute("PRAGMA journal_mode=DELETE")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS cves (id TEXT PRIMARY KEY, record TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS identities (identity TEXT, cve_id TEXT,
                PRIMARY KEY(identity, cve_id));
            CREATE INDEX IF NOT EXISTS identities_cve ON identities(cve_id);
            CREATE TABLE IF NOT EXISTS events (sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT UNIQUE NOT NULL, repo_id TEXT NOT NULL, detected_at TEXT NOT NULL,
                kind TEXT NOT NULL, payload TEXT NOT NULL);
        """)
        # Upgrade existing saved scans without repeating network checks.
        if self.get("security_report") is None and self.get("last_run") is not None:
            self.put("last_run", self.get("last_run"))

    def close(self):
        self.db.close()

    def get(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key: str, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (key, json.dumps(value)))
            if key == "last_run":
                from bridgewatch_monitor.security.report import report_snapshot
                report = report_snapshot(self.scans(), value)
                self.db.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)",
                                ("security_report", json.dumps(report)))

    def put_cve(self, record: dict, identities: list[str]):
        self.put_cves([(record, identities)])

    def put_cves(self, rows: list[tuple[dict, list[str]]]):
        """Batch snapshot imports to avoid a disk sync per CVE record."""
        with self.db:
            for record, identities in rows:
                cve_id = record["cveMetadata"]["cveId"]
                self.db.execute("INSERT OR REPLACE INTO cves VALUES (?, ?)", (cve_id, json.dumps(record)))
                self.db.execute("DELETE FROM identities WHERE cve_id=?", (cve_id,))
                self.db.executemany("INSERT OR IGNORE INTO identities VALUES (?, ?)", ((i, cve_id) for i in identities))

    def matching_cves(self, identities: list[str]) -> list[dict]:
        records = {}
        for identity in identities:
            for cve_id, raw in self.db.execute("SELECT c.id, c.record FROM cves c JOIN identities i ON c.id=i.cve_id WHERE i.identity=?", (identity,)):
                records[cve_id] = json.loads(raw)
        return list(records.values())

    def save_scan(self, scan: dict) -> list[SecurityEvent]:
        """Snapshot and events commit together. Repeated observations emit nothing.

        Event identity includes the previous state to preserve transitions back
        to an earlier advisory state. Revisions are ordered by outbox sequence.
        """
        key = f"scan:{scan['repo_id']}"
        previous = self.get(key, {})
        old = {f["key"]: f for f in previous.get("findings", [])}
        new = {f["key"]: f for f in scan["findings"]}
        changes = []
        for finding_key in sorted(old.keys() | new.keys()):
            before, after = old.get(finding_key), new.get(finding_key)
            if before != after:
                changes.append(("finding_updated" if after else "finding_no_longer_reported", {"previous": before, "finding": after}))
        if scan["errors"] != previous.get("errors", []):
            changes.append(("coverage_degraded" if scan["errors"] else "coverage_restored", {"errors": scan["errors"]}))
        # Each scan stores a monotonically increasing generation for transition IDs.
        scan["generation"] = previous.get("generation", 0) + 1
        events = []
        with self.db:
            for kind, payload in changes:
                event = SecurityEvent(digest([key, scan["generation"], kind, payload]), scan["repo_id"], scan["checked_at"], kind, payload)
                self.db.execute("INSERT INTO events(event_id,repo_id,detected_at,kind,payload) VALUES (?,?,?,?,?)",
                                (event.event_id, event.repo_id, event.detected_at, event.kind, json.dumps(payload)))
                events.append(event)
            self.db.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (key, json.dumps(scan)))
        return events

    def events(self, after: int = 0, limit: int = 1000) -> list[dict]:
        return [{"sequence": row[0], **asdict(SecurityEvent(row[1], row[2], row[3], row[4], json.loads(row[5])))}
                for row in self.db.execute("SELECT * FROM events WHERE sequence>? ORDER BY sequence LIMIT ?", (after, limit))]

    def scans(self) -> list[dict]:
        return [json.loads(row[0]) for row in self.db.execute("SELECT value FROM kv WHERE key LIKE 'scan:%' ORDER BY key")]
