"""HTTP contract and recovery tests using synthetic records, never live feeds."""

import io
import json
import zipfile
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from bridgewatch_monitor.security.feeds import (
    CVE_RELEASE,
    KEV_MIRROR,
    KEV_URL,
    Feeds,
    affected_identities,
    cve_url,
)
from bridgewatch_monitor.security.inventory import Dependency, SecurityError
from bridgewatch_monitor.security.store import SecurityStore

DEP = Dependency("repo", "PyPI", "demo", "1.0", "uv.lock")


@pytest.fixture
def store(tmp_path):
    value = SecurityStore(tmp_path)
    yield value
    value.close()


def feed(store, handler):
    return Feeds(store, httpx.Client(transport=httpx.MockTransport(handler)))


def test_osv_batches_deduplicates_queries_and_paginates_each_result(store):
    calls = []
    def handler(request):
        calls.append(request)
        if request.url.path == "/v1/querybatch":
            queries = json.loads(request.content)["queries"]
            assert len(queries) == 1
            if "page_token" not in queries[0]:
                return httpx.Response(200, json={"results": [{"vulns": [{"id": "GHSA-a"}], "next_page_token": "second"}]})
            return httpx.Response(200, json={"results": [{"vulns": [{"id": "GHSA-b"}]}]})
        advisory_id = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json={"id": advisory_id, "withdrawn": "2026-01-01" if advisory_id == "GHSA-b" else None})
    values = feed(store, handler).osv([DEP, Dependency("other", "PyPI", "demo", "1.0", "uv.lock")])
    assert [r["id"] for r in values[DEP.query_key]] == ["GHSA-a"]
    assert len(calls) == 4


def test_osv_rejects_truncated_batches(store):
    with pytest.raises(SecurityError, match="batch"):
        feed(store, lambda r: httpx.Response(200, json={"results": []})).osv([DEP])


def test_osv_repeated_pagination_token_fails(store):
    with pytest.raises(SecurityError, match="repeated"):
        feed(store, lambda r: httpx.Response(200, json={"results": [{"next_page_token": "same"}]})).osv([DEP])


def test_github_includes_malware_and_unreviewed_and_follows_pages(store, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-secret")
    kinds, pages = [], []
    def handler(request):
        assert request.headers["Authorization"] == "Bearer test-secret"
        if request.url.params.get("page") == "2":
            pages.append(2)
            return httpx.Response(200, json=[{"ghsa_id": "GHSA-b"}])
        kinds.append(request.url.params["type"])
        headers = {"Link": '<https://api.github.com/advisories?page=2>; rel="next"'} if kinds[-1] == "reviewed" else {}
        return httpx.Response(200, headers=headers, json=[{"ghsa_id": "GHSA-a"}])
    rows = feed(store, handler).github([DEP])
    assert kinds == ["reviewed", "unreviewed", "malware"]
    assert pages == [2]
    assert {r["ghsa_id"] for r in rows} == {"GHSA-a", "GHSA-b"}


def test_github_does_not_forward_token_to_untrusted_pagination(store):
    def handler(request):
        return httpx.Response(200, json=[], headers={"Link": '<https://evil.example/?page=2>; rel="next"'})
    with pytest.raises(SecurityError, match="pagination"):
        feed(store, handler).github([DEP])


def test_conditional_kev_cache_and_credentials_are_host_scoped(store, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "test-secret")
    calls = []
    def handler(request):
        assert "Authorization" not in request.headers
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(200, headers={"etag": "version1"}, json={"count": 1, "vulnerabilities": [{"cveID": "CVE-2026-12345"}]})
        assert request.headers["If-None-Match"] == "version1"
        return httpx.Response(304)
    source = feed(store, handler)
    assert source.kev() == source.kev()


def test_rate_limit_fails_without_advancing_cve_checkpoint(store):
    store.put("cve_checkpoint", "2026-01-01T00:00:00Z")
    with pytest.raises(SecurityError, match="429"):
        feed(store, lambda r: httpx.Response(429, headers={"Retry-After": "60"})).sync_cves()
    assert store.get("cve_checkpoint") == "2026-01-01T00:00:00Z"


def test_rate_limit_cooldown_survives_new_client(store):
    calls = []
    def handler(request):
        calls.append(request)
        return httpx.Response(429, headers={"Retry-After": "600"})
    for index in range(2):
        with pytest.raises(SecurityError, match="429" if index == 0 else "cooldown"):
            feed(store, handler).json("https://api.osv.dev/v1/querybatch", body={"queries": []})
    assert len(calls) == 1


def test_cisa_official_mirror_fallback(store):
    calls = []
    def handler(request):
        calls.append(str(request.url))
        if str(request.url) == KEV_URL:
            return httpx.Response(403)
        return httpx.Response(200, json={"count": 0, "vulnerabilities": []})
    assert feed(store, handler).kev() == {}
    assert calls == [KEV_URL, KEV_MIRROR]
    assert store.get("kev_provider") == KEV_MIRROR


def cve_record(cve_id="CVE-2026-12345"):
    return {"cveMetadata": {"cveId": cve_id, "state": "PUBLISHED"}, "containers": {"cna": {
        "affected": [{"packageURL": "pkg:pypi/demo", "versions": [{"version": "1.0", "status": "affected"}]}]}}}


def delta(now, ids):
    return {"fetchTime": now.isoformat(), "new": [{"cveId": value} for value in ids], "updated": [], "error": []}


def test_cve_partial_failure_replays_before_advancing_checkpoint(store):
    now = datetime.now(UTC)
    previous = (now - timedelta(minutes=5)).isoformat()
    store.put("cve_checkpoint", previous)
    fail = [True]
    requested = []
    def handler(request):
        if str(request.url).endswith("deltaLog.json"):
            return httpx.Response(200, json=[delta(now, ["CVE-2026-12345", "CVE-2026-12346"]), delta(now - timedelta(minutes=10), [])])
        cve_id = request.url.path.rsplit("/", 1)[-1].removesuffix(".json")
        requested.append(cve_id)
        if cve_id.endswith("12346") and fail[0]:
            return httpx.Response(503)
        return httpx.Response(200, json=cve_record(cve_id))
    source = feed(store, handler)
    with pytest.raises(SecurityError, match="503"):
        source.sync_cves()
    assert store.get("cve_checkpoint") == previous
    fail[0] = False
    source.sync_cves()
    assert store.get("cve_checkpoint") == now.isoformat()
    assert requested.count("CVE-2026-12345") == 2
    assert len(store.matching_cves(["PyPI:demo"])) == 2


@pytest.mark.parametrize("wrapped", [False, True])
def test_bootstrap_streams_archive_without_extracting_paths(store, tmp_path, wrapped):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("../../CVE-2026-12345.json", json.dumps(cve_record()))
    if wrapped:
        outer = io.BytesIO()
        with zipfile.ZipFile(outer, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
            zipped.writestr("cves.zip", archive.getvalue())
        archive = outer
    def handler(request):
        if str(request.url) == CVE_RELEASE:
            return httpx.Response(200, json={"assets": [{"name": "2026-10-31_all_CVEs_at_midnight.zip.zip",
                "browser_download_url": "https://github.com/CVEProject/cvelistV5/releases/download/release/all.zip"}]})
        return httpx.Response(200, content=archive.getvalue())
    source = feed(store, handler)
    assert source.bootstrap_cves() == "2026-10-31T00:00:00+00:00"
    assert len(store.matching_cves(["PyPI:demo"])) == 1
    assert not (tmp_path.parent / "CVE-2026-12345.json").exists()


@pytest.mark.parametrize("kind", ["empty", "corrupt", "recursive", "mismatched_id", "oversized"])
def test_bad_nested_snapshot_does_not_advance_checkpoint(store, monkeypatch, kind):
    from bridgewatch_monitor.security import feeds as module
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as zipped:
        if kind == "recursive":
            zipped.writestr("cves.zip", b"unsupported additional nesting")
        elif kind == "mismatched_id":
            zipped.writestr("CVE-2026-12345.json", json.dumps(cve_record("CVE-2026-12346")))
        elif kind != "empty":
            zipped.writestr("CVE-2026-12345.json", json.dumps(cve_record()))
    outer = io.BytesIO()
    with zipfile.ZipFile(outer, "w", compression=zipfile.ZIP_DEFLATED) as zipped:
        zipped.writestr("cves.zip", b"broken" if kind == "corrupt" else inner.getvalue())
    if kind == "oversized":
        # Exercise the declared inner member size check without a huge fixture.
        monkeypatch.setattr(module, "MAX_SNAPSHOT_BYTES", len(inner.getvalue()) - 1)
    source = feed(store, lambda r: httpx.Response(500))
    if kind == "empty":
        assert source._import_snapshot(outer) == 0
    else:
        with pytest.raises((SecurityError, zipfile.BadZipFile)):
            source._import_snapshot(outer)
    assert store.get("cve_checkpoint") is None


def test_expired_delta_window_requires_bootstrap(store, monkeypatch):
    now = datetime.now(UTC)
    store.put("cve_checkpoint", (now - timedelta(days=60)).isoformat())
    source = feed(store, lambda r: httpx.Response(200, json=[delta(now, [])]))
    calls = []
    monkeypatch.setattr(source, "bootstrap_cves", lambda: calls.append(True) or now.isoformat())
    source.sync_cves()
    assert calls == [True]


def test_stale_cve_source_is_not_reported_healthy(store):
    old = datetime.now(UTC) - timedelta(hours=2)
    with pytest.raises(SecurityError, match="stale"):
        feed(store, lambda r: httpx.Response(200, json=[delta(old, [])])).sync_cves()


def test_purls_and_registry_identities():
    assert affected_identities({"packageURL": "pkg:npm/%40scope/name@1.2.0"}) == ["npm:@scope/name"]
    assert affected_identities({"collectionURL": "https://pypi.org", "packageName": "Demo_Pkg"}) == ["PyPI:demo-pkg"]
    assert cve_url("CVE-2026-12345").endswith("/2026/12xxx/CVE-2026-12345.json")
    with pytest.raises(SecurityError):
        cve_url("../../secret")


def test_osv_rechecks_batch_and_only_reuses_matching_revisions(store):
    details = []
    def handler(request):
        if request.url.path.endswith("querybatch"):
            return httpx.Response(200, json={"results": [{"vulns": [{"id": "A", "modified": revision}]}]})
        details.append(revision)
        return httpx.Response(200, json={"id": "A", "modified": revision, "withdrawn": revision == "2"})

    for revision in ["1", "1", "2", "2", None, None]:
        records = feed(store, handler).osv([DEP])
        assert bool(records[DEP.query_key]) == (revision != "2")
    assert details == ["1", "2", None, None]


def test_github_revalidates_cached_pages_including_pagination(store):
    def handler(request):
        if request.url.params.get("page") == "2":
            return httpx.Response(200, json=[{"ghsa_id": f"second-{iteration}"}])
        if iteration:
            assert request.headers["if-none-match"] == '"abc"'
            return httpx.Response(304)
        headers = {"etag": '"abc"', "Link": '<https://api.github.com/advisories?page=2>; rel="next"'}
        return httpx.Response(200, json=[{"ghsa_id": "first"}], headers=headers)
    for iteration in range(2):
        assert [row["ghsa_id"] for row in feed(store, handler).github([DEP])] == ["first", f"second-{iteration}"]


def test_cve_overlap_replays_changed_entries_only(store):
    now = datetime.now(UTC)
    store.put("cve_checkpoint", now.isoformat())
    log = [delta(now, ["CVE-2026-12345"])]
    calls = []
    def handler(request):
        if request.url.path.endswith("deltaLog.json"):
            return httpx.Response(200, json=log)
        calls.append(request.url)
        return httpx.Response(200, json=cve_record())

    feed(store, handler).sync_cves()
    feed(store, handler).sync_cves()
    assert len(calls) == 1
    log[0]["new"][0]["dateUpdated"] = now.isoformat()
    feed(store, handler).sync_cves()
    assert len(calls) == 2
