"""Exercise built monitor -> read-only API volume -> dashboard proxy, offline.

Run from the repository root after building monitor, rag and dashboard images.
Uses isolated containers and storage; removes them on success or failure.
"""

import json
import subprocess
import time
import uuid


SEED = '''
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from bridgewatch_monitor.security.store import SecurityStore

scenario = sys.argv[1]
store = SecurityStore(Path("/data/monitor"))
if scenario != "empty":
    timestamp = datetime.now(timezone.utc)
    if scenario == "stale":
        timestamp -= timedelta(hours=1)
    timestamp = timestamp.isoformat()
    findings = [{
        "key": lockfile, "advisory_id": "GHSA-test-only",
        "aliases": ["GHSA-test-only"],
        "dependency": {"repo_id": "smoke-test", "ecosystem": "PyPI",
                       "name": "example-package", "version": "1.0", "lockfile": lockfile},
        "severity": "critical", "priority": "emergency", "affected": True,
        "known_exploited": True, "bypass_wait": True, "fixed_versions": ["1.1"],
        "evidence": [{"source": "osv", "advisory_id": "GHSA-test-only",
                      "modified": timestamp, "title": "Synthetic smoke test"}],
    } for lockfile in ("monitor/uv.lock", "rag/uv.lock")]
    errors = [{"source": "cve", "error": "Synthetic outage"}] if scenario == "incomplete" else []
    store.save_scan({"repo_id": "smoke-test", "checked_at": timestamp,
                    "complete": not errors, "errors": errors,
                    "inventory": [], "findings": findings})
    store.put("last_run", {"checked_at": timestamp, "complete": not errors,
                          "repo_ids": ["smoke-test"], "errors": errors, "feeds": {}})
store.close()
'''

FETCH = '''
import json, sys
from urllib.request import urlopen
from urllib.error import HTTPError
try:
    response = urlopen(sys.argv[1], timeout=3)
except HTTPError as error:
    response = error
with response:
    print(json.dumps({"code": response.status,
                      "cache": response.headers.get("Cache-Control"),
                      "body": json.loads(response.read())}))
'''


def docker(*args, input=None):
    return subprocess.run(["docker", *args], input=input, text=True,
                          capture_output=True, check=True, timeout=60).stdout.strip()


def main():
    name = "bridgewatch-report-test-" + uuid.uuid4().hex[:12]
    volume, rag, dashboard = name + "-data", name + "-rag", name + "-dashboard"

    def seed(scenario):
        docker("run", "--rm", "-i", "--network", "none", "--entrypoint", "python",
               "-v", volume + ":/data/monitor", "bridgewatch-monitor", "-", scenario, input=SEED)

    def fetch(path, proxy=True):
        url = f"http://{dashboard}/api{path}" if proxy else f"http://localhost:8000{path}"
        return json.loads(docker("exec", rag, "python", "-c", FETCH, url))

    try:
        docker("network", "create", "--internal", name)
        docker("volume", "create", volume)
        seed("empty")  # Initialize ownership as the monitor's unprivileged user.
        docker("run", "-d", "--name", rag, "--network", name,
               "-v", volume + ":/data/monitor:ro", "bridgewatch-rag")
        docker("run", "-d", "--name", dashboard, "--network", name,
               "-e", f"RAG_API_URL=http://{rag}:8000", "bridgewatch-dashboard")
        deadline = time.monotonic() + 45
        while True:
            try:
                assert fetch("/health")["code"] == 200
                break
            except (subprocess.CalledProcessError, AssertionError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(1)
        assert fetch("/security/reports")["body"]["status"] == "not_scanned"
        for scenario in ("complete", "stale", "incomplete"):
            seed(scenario)  # Writer exits before the read, reproducing the WAL bug.
            for proxy in (False, True):
                result = fetch("/security/reports/smoke-test", proxy)
                assert result["code"] == 200, result
                assert result["cache"] == "no-store", result
                report = result["body"]
                assert report["status"] == scenario, report
                repo = report["repositories"][0]
                assert repo["status"] == scenario, repo
                assert repo["summary"]["findings"] == 1, repo
                assert repo["summary"]["finding_occurrences"] == 2, repo
                assert repo["summary"]["by_priority"]["emergency"] == 1, repo
            print(f"PASS: {scenario} report through read-only API volume and dashboard proxy", flush=True)
        assert fetch("/security/reports/missing")["code"] == 404
        print("PASS: unscanned and missing-repository responses", flush=True)
    finally:
        for args in (("rm", "-f", dashboard, rag), ("volume", "rm", volume), ("network", "rm", name)):
            subprocess.run(["docker", *args], capture_output=True, timeout=60)


if __name__ == "__main__":
    main()
