"""Synthetic inventories, advisory ranges, optional GitHub graph and registry metadata."""

import json

import httpx
import pytest
from test_security import NOW, FakeFeeds

from bridgewatch_monitor.github import GitHubClient
from bridgewatch_monitor.security import enrich
from bridgewatch_monitor.security.check import run_security_check
from bridgewatch_monitor.security.connected import _inventory, publish_snapshot
from bridgewatch_monitor.security.inventory import read_inventory
from bridgewatch_monitor.security.ranges import compare
from bridgewatch_monitor.security.resolver import resolve
from bridgewatch_monitor.security.sbom import parse_bom
from bridgewatch_monitor.security.store import SecurityStore


@pytest.fixture
def db(tmp_path):
    store = SecurityStore(tmp_path / "data")
    store.put("cve_checkpoint", NOW)
    yield store
    store.close()


@pytest.mark.parametrize(("filename", "raw"), [
    ("poetry.lock", '[[package]]\nname="demo"\nversion="1.2.0"'),
    ("Pipfile.lock", json.dumps({"_meta": {"sources": [{"url": "https://pypi.org/simple"}]},
                                 "default": {"demo": {"version": "==1.2.0"}}, "develop": {}})),
    ("yarn.lock", '# yarn lockfile v1\n\ndemo@^1:\n  version "1.2.0"\n  resolved "https://registry.yarnpkg.com/demo"'),
    ("yarn.lock", '__metadata:\n  version: 8\n"demo@npm:^1":\n  version: 1.2.0\n  resolution: "demo@npm:1.2.0"'),
    ("pnpm-lock.yaml", "lockfileVersion: '9.0'\npackages:\n  demo@1.2.0:\n    resolution: {integrity: dummy}"),
    ("pnpm-lock.yaml", "lockfileVersion: '6.0'\npackages:\n  /demo@1.2.0(peer@3):\n    resolution: {integrity: dummy}"),
])
def test_lock_formats_override_adjacent_manifest(tmp_path, filename, raw):
    (tmp_path / filename).write_text(raw)
    if filename in ("poetry.lock", "Pipfile.lock"):
        (tmp_path / "requirements.txt").write_text("demo>=1")
    else:
        (tmp_path / "package.json").write_text('{"dependencies":{"demo":"^1"}}')
    result = read_inventory(tmp_path, "repo")
    assert not result.issues and not result.declarations
    assert [(d.name, d.version) for d in result.dependencies] == [("demo", "1.2.0")]


@pytest.mark.parametrize(("filename", "raw"), [
    ("poetry.lock", '[[package]]\nname="demo"\nversion="1.0"\n[package.source]\ntype="git"'),
    ("Pipfile.lock", '{"_meta":{"sources":[{"url":"https://private.example"}]}}'),
    ("pnpm-lock.yaml", "lockfileVersion: 9\npackages: &x [*x]"),
    ("yarn.lock", '__metadata: {}\nfoo: {resolution: "demo@patch:local"}'),
])
def test_unsupported_lock_fails_closed(tmp_path, filename, raw):
    (tmp_path / filename).write_text(raw)
    result = read_inventory(tmp_path, "repo")
    assert result.issues and not result.dependencies


@pytest.mark.parametrize(("ecosystem", "spec", "expected"), [
    ("PyPI", ">=2.1,<2.4", "all"), ("PyPI", ">=2,<3", "some"), ("PyPI", ">=2.5", "none"),
    ("PyPI", "==2.*", "some"), ("PyPI", "!=2.*,>=2", "none"), ("PyPI", "", "unknown"),
    ("npm", "^2.0.0", "some"), ("npm", "~2.1.1", "all"), ("npm", ">=2.5.0", "none"),
    ("npm", "^1 || ^3", "none"), ("npm", "latest", "unknown"),
])
def test_range_intersection(ecosystem, spec, expected):
    assert compare(ecosystem, spec, ">=2.1.0, <2.5.0") == expected


def test_partial_ranges_never_trigger_emergencies(tmp_path, db):
    (tmp_path / "requirements.txt").write_text("demo>=2,<3\nunknown\n-c other.in")
    (tmp_path / "other.in").write_text("demo>=2.1")
    result = read_inventory(tmp_path, "repo")
    result.public = True
    feeds = FakeFeeds()
    feeds.github = lambda deps: [{"ghsa_id": "GHSA-example", "severity": "critical", "vulnerabilities": [
        {"package": {"name": "demo", "ecosystem": "pip"}, "vulnerable_version_range": ">=2.1,<2.5"}]}]
    feeds.kev = lambda: {"GHSA-example": {}}
    feeds.osv = lambda deps: pytest.fail("range sent to OSV") if deps else {}
    run = run_security_check({"repo": result}, {}, db, feeds, NOW)
    assert not run["complete"] and not run["emergencies"]
    finding, = db.get("scan:repo")["findings"]
    assert not finding["interrupt_scheduler"] and not finding["bypass_wait"]
    row, = db.get("security_report")["repositories"]
    assert row["inventory"]["version_counts"]["unresolved"] == 2
    assert row["findings"][0]["applicability"] == "potential"
    assert row["findings"][0]["priority"] == "investigate"


def test_repository_boms_and_lock_precedence(tmp_path):
    (tmp_path / "sbom.json").write_text(json.dumps({"bomFormat": "CycloneDX", "components": [
        {"purl": "pkg:pypi/demo@1.2.0"}, {"purl": "pkg:npm/%40scope/lib@1.0.0"},
        {"purl": "pkg:pypi/unpinned"}, {"purl": "pkg:pypi/hidden@1?repository_url=private"}]}))
    (tmp_path / "requirements.txt").write_text("demo==1.2.0")
    result = read_inventory(tmp_path, "repo")
    assert {(d.name, d.basis) for d in result.dependencies} == {("demo", ""), ("@scope/lib", "sbom")}


def test_github_async_and_private_snapshot(tmp_path, db):
    requests = []
    job = "4bab1a7e-da63-4828-9488-44e0e01a7c1b"

    def handler(request):
        requests.append(request.url.path)
        if request.url.host != "api.github.com":
            assert "authorization" not in request.headers
            return httpx.Response(200, json={"sbom": {"spdxVersion": "SPDX-2.3", "packages": [
                {"externalRefs": [{"referenceType": "purl", "referenceLocator": "pkg:pypi/extra@1.2.0"}]}]}})
        if request.url.path.endswith("generate-report"):
            return httpx.Response(201, json={"sbom_url": "https://api.github.com/example/" + job})
        if request.url.path.endswith(job):
            if requests.count(request.url.path) == 1:
                return httpx.Response(202)
            return httpx.Response(302, headers={"Location": "https://example.blob.core.windows.net/file"})
        if request.url.path.endswith("HEAD"):
            return httpx.Response(200, text="a" * 40)
        return httpx.Response(200, json={"tree": []})

    with GitHubClient("test", transport=httpx.MockTransport(handler)) as client:
        assert _inventory(client, "org/demo", db).sbom_status == "pending"
        result = _inventory(client, "org/demo", db)
        assert result.sbom_status == "available"
        assert _inventory(client, "org/demo", db).dependencies == result.dependencies
    assert sum(p.endswith("generate-report") for p in requests) == 1
    bom = db.get("cyclonedx:org/demo")
    assert parse_bom(bom, "org/demo", "example")[0].name == "extra"
    feeds = FakeFeeds()
    feeds.record = None
    run_security_check({"org/demo": result}, {}, db, feeds, NOW)
    publish_snapshot(db, tmp_path / "view.json")
    assert "extra" not in (tmp_path / "view.json").read_text()


@pytest.mark.parametrize("visibility", ["private", "internal", "missing", "public"])
def test_estimates_require_fresh_public_confirmation(tmp_path, db, monkeypatch, visibility):
    (tmp_path / "requirements.txt").write_text("demo-pkg>=1\n")
    calls = []

    def resolver(rows):
        calls.append(rows)
        return [["PyPI", "demo-pkg", "1.2.0", "requirements.txt"]]
    monkeypatch.setattr(enrich, "run_resolver", resolver)

    def handler(request):
        if "sbom" in request.url.path or visibility == "missing":
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"private": visibility != "public", "visibility": visibility, "full_name": "org/demo"})

    with GitHubClient("test", transport=httpx.MockTransport(handler)) as client:
        for _ in range(2):
            result = enrich.enrich(client, "org/demo", read_inventory(tmp_path, "org/demo"), db)
        assert len(calls) == int(visibility == "public")
        if visibility == "public":
            run = run_security_check({"org/demo": result}, {}, db, FakeFeeds(), NOW)
            assert run["emergencies"] == 0
            repo = db.get("security_report")["repositories"][0]
            assert repo["findings"][0]["package"]["version_basis"] == "estimated"
            assert repo["inventory"]["version_counts"]["estimated"] == 1
            assert repo["inventory"]["version_counts"]["unresolved"] == 0
            visibility = "private"
            assert not enrich.enrich(client, "org/demo", read_inventory(tmp_path, "org/demo"), db).dependencies
        else:
            assert not result.dependencies


def test_estimator_is_bounded_and_metadata_only():
    def handler(request):
        assert request.url.host in {"pypi.org", "registry.npmjs.org"}
        if request.url.host == "pypi.org":
            return httpx.Response(200, json={"releases": {"1.0": [{"packagetype": "bdist_wheel"}],
                                                          "1.1": [{"packagetype": "bdist_wheel", "yanked": True}]},
                                             "info": {"requires_dist": ["child==1.0"]}})
        return httpx.Response(200, json={"versions": {"1.0.0": {}, "2.0.0": {}}})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        rows = resolve(client, [("PyPI", "app", "", "requirements.txt"), ("npm", "demo", "^1", "package.json")])
    assert {(d[1], d[2]) for d in rows} == {("app", "1.0"), ("child", "1.0"), ("demo", "1.0.0")}
    assert enrich.run_resolver([]) == []


def test_matching_estimate_and_range_share_one_finding(tmp_path, db):
    (tmp_path / "requirements.txt").write_text("demo-pkg>=1,<1.3")
    result = read_inventory(tmp_path, "repo")
    from dataclasses import replace
    result.dependencies.append(replace(result.declarations[0], basis="estimated", version="1.2.0"))
    result.public = True
    feeds = FakeFeeds()
    feeds.github = lambda deps: [{"ghsa_id": "GHSA-demo", "vulnerabilities": [
        {"package": {"name": "demo-pkg", "ecosystem": "pip"}, "vulnerable_version_range": ">=1,<2"}]}]
    run_security_check({"repo": result}, {}, db, feeds, NOW)
    row, = db.get("security_report")["repositories"]
    finding, = row["findings"]
    assert finding["applicability"] == "affected_by_declaration"
    assert finding["package"]["version_basis"] == "range"
    assert not finding["action"]["bypass_wait"]
    assert {source["id"] for source in finding["sources"]} == {"github", "osv"}


def test_incompatible_worker_does_not_estimate(tmp_path, db, monkeypatch):
    (tmp_path / "pyproject.toml").write_text('[project]\nrequires-python=">=99"\ndependencies=["demo>=1"]')
    result = read_inventory(tmp_path, "repo")
    monkeypatch.setattr(enrich, "run_resolver", lambda rows: pytest.fail("unsupported Python target"))
    with GitHubClient("test", transport=httpx.MockTransport(lambda req: httpx.Response(200, json={
        "full_name": "org/demo", "visibility": "public", "private": False,
    }))) as client:
        enriched = enrich.enrich(client, "org/demo", result, db)
    assert enriched.public and not enriched.dependencies and enriched.declarations


def test_private_range_uses_local_cve_index_without_registry_queries(tmp_path, db):
    (tmp_path / "requirements.txt").write_text("local-lib>=1,<3")
    db.put_cve({"cveMetadata": {"cveId": "CVE-2026-0001", "state": "PUBLISHED"},
                "containers": {"cna": {"affected": [{"packageURL": "pkg:pypi/local-lib", "versions": [
                    {"status": "affected", "versionType": "pep440", "version": "1", "lessThan": "2"}]}]}}},
               ["PyPI:local-lib"])
    feeds = FakeFeeds()
    feeds.osv = lambda rows: pytest.fail("unexpected OSV query") if rows else {}
    feeds.github = lambda rows: pytest.fail("unexpected GitHub advisory query") if rows else []
    run_security_check({"repo": tmp_path}, {}, db, feeds, NOW)
    finding, = db.get("security_report")["repositories"][0]["findings"]
    assert finding["applicability"] == "potential"
    assert finding["priority"] == "investigate"


def test_report_does_not_publish_unresolved_names_or_component_list(tmp_path, db):
    (tmp_path / "requirements.txt").write_text("hidden-package\nother-package==1.0")
    feeds = FakeFeeds()
    feeds.record = None
    run_security_check({"repo": tmp_path}, {}, db, feeds, NOW)
    destination = tmp_path / "public.json"
    publish_snapshot(db, destination)
    payload = destination.read_text()
    assert "hidden-package" not in payload and "other-package" not in payload
    assert json.loads(payload)["repositories"][0]["inventory"]["version_counts"]["unresolved"] == 1
