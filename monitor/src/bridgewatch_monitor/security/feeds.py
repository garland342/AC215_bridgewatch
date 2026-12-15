"""Public feed adapters. Never execute advisory content or follow supplied URLs.

OSV performs ecosystem-aware package/version matching. CVE uses an indexed
official snapshot plus the rolling delta log; no dependency on NVD enrichment.
"""

import json
import os
import re
import tempfile
import time
import zipfile
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import quote, unquote, urlparse

import httpx

from bridgewatch_monitor.security.inventory import Dependency, SecurityError, canonical_name
from bridgewatch_monitor.security.policy import timestamp
from bridgewatch_monitor.security.store import SecurityStore, digest

CVE_ROOT = "https://raw.githubusercontent.com/CVEProject/cvelistV5/main/cves"
CVE_RELEASE = "https://api.github.com/repos/CVEProject/cvelistV5/releases/latest"
KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
KEV_MIRROR = "https://raw.githubusercontent.com/cisagov/kev-data/develop/known_exploited_vulnerabilities.json"
CVE_ID = re.compile(r"CVE-(\d{4})-(\d{4,})\Z")
MAX_SNAPSHOT_BYTES = 2 * 1024**3


def cve_url(cve_id: str) -> str:
    match = CVE_ID.fullmatch(cve_id)
    if not match:
        raise SecurityError("invalid CVE ID")
    year, number = match.groups()
    return f"{CVE_ROOT}/{year}/{number[:-3]}xxx/{cve_id}.json"


def affected_identities(affected: dict) -> list[str]:
    result = []
    purl = affected.get("packageURL", "")
    if purl.startswith("pkg:"):
        kind, _, name = purl[4:].partition("/")
        name = unquote(name.split("?", 1)[0].split("#", 1)[0])
        if "@" in name[1:]:
            name = name.rsplit("@", 1)[0]
        ecosystem = {"pypi": "PyPI", "npm": "npm"}.get(kind)
        if ecosystem and name:
            result.append(f"{ecosystem}:{canonical_name(ecosystem, name)}")
    registry = urlparse(affected.get("collectionURL", "")).hostname
    ecosystem = {"pypi.org": "PyPI", "www.npmjs.com": "npm", "registry.npmjs.org": "npm"}.get(registry)
    if ecosystem and affected.get("packageName"):
        result.append(f"{ecosystem}:{canonical_name(ecosystem, affected['packageName'])}")
    if affected.get("vendor") and affected.get("product"):
        result.append("vendor:" + affected["vendor"].casefold() + ":" + affected["product"].casefold())
    return result


def cve_identities(record: dict) -> list[str]:
    return [identity for container in [record.get("containers", {}).get("cna", {}), *record.get("containers", {}).get("adp", [])]
            for affected in container.get("affected", []) for identity in affected_identities(affected)]


class Feeds:
    def __init__(self, store: SecurityStore, client: httpx.Client):
        self.store, self.client = store, client

    def request(self, method: str, url: str, **kwargs) -> httpx.Response:
        host = urlparse(url).hostname
        retry_at = self.store.get("retry:" + host, 0)
        if retry_at > time.time():
            raise SecurityError(f"{host}: rate-limit cooldown until {datetime.fromtimestamp(retry_at, UTC).isoformat()}")
        response = self.client.request(method, url, **kwargs)
        if response.status_code == 429 or (response.status_code == 403 and response.headers.get("x-ratelimit-remaining") == "0") or (response.status_code == 503 and "retry-after" in response.headers):
            retry_at = time.time() + 60
            retry_after = response.headers.get("retry-after", "")
            try:
                retry_at = max(retry_at, time.time() + float(retry_after))
            except ValueError:
                try:
                    retry_at = max(retry_at, parsedate_to_datetime(retry_after).timestamp())
                except (ValueError, TypeError):
                    pass
            try:
                retry_at = max(retry_at, float(response.headers.get("x-ratelimit-reset", "0")))
            except ValueError:
                pass
            self.store.put("retry:" + host, retry_at)
        return response

    def json(self, url: str, *, body=None, conditional: bool = False):
        """Only send the GitHub credential to api.github.com; redact HTTP errors."""
        headers = {"User-Agent": "bridgewatch-security-monitor"}
        if urlparse(url).hostname == "api.github.com" and os.environ.get("GITHUB_TOKEN"):
            headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
        cache = self.store.get("http:" + url) if conditional else None
        if cache and cache.get("etag"):
            headers["If-None-Match"] = cache["etag"]
        response = self.request("POST" if body is not None else "GET", url, json=body, headers=headers)
        if response.status_code == 304 and cache:
            return cache["data"]
        if response.status_code != 200:
            raise SecurityError(f"{urlparse(url).hostname}: HTTP {response.status_code}; retry on next scheduled check")
        data = response.json()
        if conditional:
            self.store.put("http:" + url, {"etag": response.headers.get("etag"), "data": data})
        return data

    def osv(self, dependencies: list[Dependency]) -> dict[tuple, list[dict]]:
        keys = sorted({d.query_key for d in dependencies if d.ecosystem in ("PyPI", "npm")})
        result = {key: [] for key in keys}
        records = {}
        for start in range(0, len(keys), 100):
            batch = keys[start:start + 100]
            pending = [(key, {"package": {"ecosystem": key[0], "name": key[1]}, "version": key[2]}) for key in batch]
            seen_tokens = set()
            while pending:
                response = self.json("https://api.osv.dev/v1/querybatch", body={"queries": [q for _, q in pending]})
                answers = response.get("results")
                if not isinstance(answers, list) or len(answers) != len(pending):
                    raise SecurityError("invalid OSV batch response")
                following = []
                for (key, query), answer in zip(pending, answers, strict=True):
                    for match in answer.get("vulns", []):
                        advisory_id = match["id"]
                        revision = match.get("modified")
                        revision_key = (advisory_id, revision)
                        if revision_key not in records:
                            cache_key = "osv:" + advisory_id
                            record = self.store.get(cache_key) if revision else None
                            if not record or record.get("modified") != revision:
                                record = self.json("https://api.osv.dev/v1/vulns/" + quote(advisory_id, safe=""))
                                if record.get("id") != advisory_id:
                                    raise SecurityError("OSV record ID mismatch")
                                if revision and record.get("modified") == revision:
                                    self.store.put(cache_key, record)
                            records[revision_key] = record
                        if not records[revision_key].get("withdrawn"):
                            result[key].append(records[revision_key])
                    token = answer.get("next_page_token")
                    if token:
                        if (key, token) in seen_tokens:
                            raise SecurityError("OSV pagination repeated a token")
                        seen_tokens.add((key, token))
                        following.append((key, {**query, "page_token": token}))
                pending = following
        self.store.prune_cache("osv:", {"osv:" + advisory_id for advisory_id, revision in records if revision})
        return result

    def kev(self) -> dict[str, dict]:
        try:
            data = self.json(KEV_URL, conditional=True)
            provider = KEV_URL
        except (httpx.HTTPError, SecurityError):
            data = self.json(KEV_MIRROR, conditional=True)
            provider = KEV_MIRROR
        if not isinstance(data.get("vulnerabilities"), list) or data.get("count") != len(data["vulnerabilities"]):
            raise SecurityError("invalid KEV catalog")
        self.store.put("kev_provider", provider)
        return {item["cveID"]: item for item in data["vulnerabilities"]}

    def github(self, dependencies: list[Dependency]) -> list[dict]:
        """Query affected package names; include malware and unreviewed reports.

        Version ranges are checked locally, so records can be shared across
        repositories and installed/candidate versions. Follow all result pages.
        """
        result = {}
        active_pages = set()
        for ecosystem in ("PyPI", "npm"):
            names = sorted({d.name for d in dependencies if d.ecosystem == ecosystem})
            for start in range(0, len(names), 20):
                for advisory_type in ("reviewed", "unreviewed", "malware"):
                    params = {"ecosystem": "pip" if ecosystem == "PyPI" else "npm",
                              "affects": ",".join(names[start:start + 20]), "type": advisory_type, "per_page": 100}
                    url = str(httpx.URL("https://api.github.com/advisories", params=params))
                    visited = set()
                    while url:
                        if url in visited or urlparse(url).hostname != "api.github.com" or urlparse(url).scheme != "https":
                            raise SecurityError("invalid GitHub advisory pagination")
                        visited.add(url)
                        headers = {"Accept": "application/vnd.github+json", "User-Agent": "bridgewatch-security-monitor"}
                        if os.environ.get("GITHUB_TOKEN"):
                            headers["Authorization"] = "Bearer " + os.environ["GITHUB_TOKEN"]
                        cache_key = "github-page:" + digest(url)
                        page = self.store.get(cache_key)
                        if page:
                            headers["If-None-Match"] = page["etag"]
                        response = self.request("GET", url, headers=headers)
                        if response.status_code == 200:
                            rows = response.json()
                            if not isinstance(rows, list):
                                raise SecurityError("invalid GitHub advisories response")
                            page = {"rows": rows, "next": response.links.get("next", {}).get("url"),
                                    "etag": response.headers.get("etag")}
                            if page["etag"]:
                                self.store.put(cache_key, page)
                        elif response.status_code != 304 or not page:
                            raise SecurityError(f"GitHub advisories: HTTP {response.status_code}")
                        if page["etag"]:
                            active_pages.add(cache_key)
                        for row in page["rows"]:
                            result[row["ghsa_id"]] = row
                        url = page["next"]
        self.store.prune_cache("github-page:", active_pages)
        return list(result.values())

    def sync_cves(self) -> None:
        """Bootstrap the full list, then replay changes with an overlap window.

        A checkpoint is committed only after every record is stored. Partial
        imports are safe to replay. Expired delta coverage triggers a new full
        snapshot, never a silent skipped interval.
        """
        log = self.json(CVE_ROOT + "/deltaLog.json", conditional=True)
        if not isinstance(log, list) or not log:
            raise SecurityError("invalid or empty CVE delta log")
        times = [timestamp(entry["fetchTime"]) for entry in log]
        age = (datetime.now(UTC) - max(times)).total_seconds()
        if not -900 <= age <= 3600:
            raise SecurityError("CVE delta log is stale or dated in the future")
        checkpoint = self.store.get("cve_checkpoint")
        replay = self.store.get("cve_replay", {})
        if not checkpoint or timestamp(checkpoint) < min(times):
            replay = {}
            self.store.put("cve_replay", {})
            checkpoint = self.bootstrap_cves()
            if timestamp(checkpoint) < min(times):
                raise SecurityError("CVE snapshot is older than available delta history")
        since = timestamp(checkpoint) - timedelta(minutes=10)
        changes = {}
        for entry in sorted(log, key=lambda x: timestamp(x["fetchTime"])):
            if timestamp(entry["fetchTime"]) < since:
                continue
            if entry.get("error"):
                raise SecurityError("CVE delta log reports upstream processing errors")
            for change in [*entry["new"], *entry["updated"]]:
                changes[change["cveId"]] = digest([entry["fetchTime"], change])
        for cve_id in sorted(changes):
            if replay.get(cve_id) == changes[cve_id]:
                continue
            record = self.json(cve_url(cve_id))
            if record.get("cveMetadata", {}).get("cveId") != cve_id:
                raise SecurityError("CVE record ID mismatch")
            self.store.put_cve(record, cve_identities(record))
        self.store.put("cve_replay", changes)
        self.store.put("cve_checkpoint", max([timestamp(checkpoint), *times]).isoformat())

    def bootstrap_cves(self) -> str:
        release = self.json(CVE_RELEASE)
        assets = [a for a in release["assets"] if "_all_CVEs_at_midnight.zip" in a["name"]]
        if len(assets) != 1:
            raise SecurityError("CVE release has no unique full snapshot")
        asset = assets[0]
        date = asset["name"][:10]
        checkpoint = timestamp(date + "T00:00:00Z").isoformat()
        url = asset["browser_download_url"]
        if not url.startswith("https://github.com/CVEProject/cvelistV5/releases/download/"):
            raise SecurityError("unexpected CVE snapshot download URL")
        # Stream to disk; never extract archive paths into the filesystem.
        with tempfile.TemporaryFile() as archive:
            with self.client.stream("GET", url, follow_redirects=True) as response:
                if response.status_code != 200:
                    raise SecurityError(f"CVE snapshot: HTTP {response.status_code}")
                size = 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_SNAPSHOT_BYTES:
                        raise SecurityError("CVE snapshot exceeds 2 GiB limit")
                    archive.write(chunk)
            archive.seek(0)
            count = self._import_snapshot(archive)
            if not count:
                raise SecurityError("empty CVE snapshot")
        self.store.put("cve_checkpoint", checkpoint)
        return checkpoint

    def _import_snapshot(self, archive, *, nested: bool = False) -> int:
        """Accept flat snapshots or the official outer ZIP containing cves.zip.

        The release's .zip.zip suffix reflects an actual nested archive. Copy
        that one member to an anonymous file, bounded in size; never extract
        archive-controlled paths or recursively unpack arbitrary ZIP members.
        """
        with zipfile.ZipFile(archive) as zipped:
            members = zipped.infolist()
            wrappers = [item for item in members if item.filename == "cves.zip"]
            if wrappers:
                if nested or len(wrappers) != 1:
                    raise SecurityError("unexpected nested CVE snapshot structure")
                wrapper = wrappers[0]
                if wrapper.file_size > MAX_SNAPSHOT_BYTES:
                    raise SecurityError("nested CVE snapshot exceeds 2 GiB limit")
                with zipped.open(wrapper) as source, tempfile.TemporaryFile() as inner:
                    size = 0
                    while chunk := source.read(1024 * 1024):
                        size += len(chunk)
                        if size > MAX_SNAPSHOT_BYTES:
                            raise SecurityError("nested CVE snapshot exceeds 2 GiB limit")
                        inner.write(chunk)
                    inner.seek(0)
                    return self._import_snapshot(inner, nested=True)
            count = 0
            batch = []
            for item in members:
                name = item.filename.rsplit("/", 1)[-1]
                if not name.endswith(".json") or not CVE_ID.fullmatch(name.removesuffix(".json")):
                    continue
                if item.file_size > 10 * 1024**2:
                    raise SecurityError("oversized CVE record")
                record = json.loads(zipped.read(item))
                if record.get("cveMetadata", {}).get("cveId") != name.removesuffix(".json"):
                    raise SecurityError("CVE snapshot record ID mismatch")
                batch.append((record, cve_identities(record)))
                if len(batch) >= 1000:
                    self.store.put_cves(batch)
                    batch = []
                count += 1
            self.store.put_cves(batch)
            return count
