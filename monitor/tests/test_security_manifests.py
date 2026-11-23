"""Manifest fallback must find pinned risks without claiming resolved coverage."""

import json
from dataclasses import asdict

import pytest

from bridgewatch_monitor.security.check import run_security_check
from bridgewatch_monitor.security.inventory import read_inventory
from bridgewatch_monitor.security.policy import upgrade_gate
from bridgewatch_monitor.security.report import present_report, render_text, report_snapshot, repository_report
from bridgewatch_monitor.security.store import SecurityStore, digest

NOW = "2026-11-12T04:00:00Z"


def identities(result):
    return {(d.name, d.version, d.lockfile) for d in result.dependencies}


def test_requirements_exact_pins_extras_markers_hashes_and_ranges(tmp_path):
    (tmp_path / "requirements.txt").write_text(
        '# ignored\nDemo_Pkg[extra]==1.2.0 ; sys_platform == "win32" \\\n'
        '    --hash=sha256:abc # retained conservatively on every platform\n'
        'requests>=2\nunpinned\nother==3.*\ninvalid==1,==2\n'
    )
    result = read_inventory(tmp_path, "repo")
    assert identities(result) == {("demo-pkg", "1.2.0", "requirements.txt")}
    assert {i.get("package") for i in result.issues} >= {"requests", "unpinned", "other", "invalid"}
    assert any("transitive" in i["reason"] for i in result.issues)


def test_requirements_includes_and_constraints_do_not_install_extra_packages(tmp_path):
    (tmp_path / "requirements.txt").write_text('-r "deps/base.txt"\n-c constraints.txt\n')
    (tmp_path / "deps").mkdir()
    (tmp_path / "deps/base.txt").write_text("demo-pkg>=1\n")
    (tmp_path / "constraints.txt").write_text("demo-pkg==1.2.0\nnot-installed==9.0\n")
    result = read_inventory(tmp_path, "repo")
    assert identities(result) == {("demo-pkg", "1.2.0", "deps/base.txt")}
    assert {f["kind"] for f in result.files} == {"manifest", "constraint"}


def test_repeated_includes_do_not_expand_exponentially(tmp_path, monkeypatch):
    from bridgewatch_monitor.security.manifests import ManifestReader
    (tmp_path / "requirements.txt").write_text("-r layer0.txt\n")
    for index in range(12):
        (tmp_path / f"layer{index}.txt").write_text(f"-r layer{index + 1}.txt\n" * 2)
    (tmp_path / "layer12.txt").write_text("demo==1.0\n")
    original = ManifestReader.read
    reads = []

    def counted(self, path, kind="manifest"):
        reads.append(path)
        assert len(reads) <= 14
        return original(self, path, kind)

    monkeypatch.setattr(ManifestReader, "read", counted)
    assert identities(read_inventory(tmp_path, "repo")) == {("demo", "1.0", "layer12.txt")}


@pytest.mark.parametrize("include", ["../outside.txt", "/tmp/outside.txt", "https://example.org/deps.txt", "missing.txt", "requirements.txt"])
def test_unsafe_or_missing_includes_never_produce_clean_coverage(tmp_path, include):
    (tmp_path / "requirements.txt").write_text(f"demo-pkg==1.2.0\n-r {include}\n")
    result = read_inventory(tmp_path, "repo")
    assert not result.dependencies
    assert len(result.issues) >= 2


def test_requirements_symlink_include_is_rejected(tmp_path):
    (tmp_path / "real.txt").write_text("demo-pkg==1.2.0\n")
    (tmp_path / "link.txt").symlink_to(tmp_path / "real.txt")
    (tmp_path / "requirements.txt").write_text("-r link.txt\n")
    result = read_inventory(tmp_path, "repo")
    assert not result.dependencies
    assert any("unsafe" in i["reason"] for i in result.issues)


@pytest.mark.parametrize("option", ["--index-url https://user:secret@private.example/simple", "--extra-index-url https://private.example", "--find-links ./wheels", "-e .", "--no-index"])
def test_custom_pip_sources_are_not_mapped_to_public_packages(tmp_path, option):
    (tmp_path / "requirements.txt").write_text(option + "\n-r requirements-dev.txt\n")
    (tmp_path / "requirements-dev.txt").write_text("private-package==1.0\n")
    result = read_inventory(tmp_path, "repo")
    assert not result.dependencies  # Also blocks independently discovered included files.
    assert "secret" not in json.dumps(result.issues)


def test_direct_url_and_environment_variable_are_never_fetched_or_echoed(tmp_path):
    (tmp_path / "requirements.txt").write_text("demo @ https://user:secret@example.org/demo.whl\n")
    result = read_inventory(tmp_path, "repo")
    assert not result.dependencies and "secret" not in json.dumps(result.issues)
    (tmp_path / "requirements.txt").write_text("demo==${VERSION}\n")
    assert not read_inventory(tmp_path, "repo").dependencies


def test_pyproject_runtime_optional_build_and_dependency_groups(tmp_path):
    (tmp_path / "pyproject.toml").write_text('''
[project]
name = "demo"
dependencies = ["demo-pkg==1.2.0", "requests>=2"]
dynamic = ["optional-dependencies"]
[project.optional-dependencies]
extra = ["extra-pkg==2.0"]
[build-system]
requires = ["builder==3.0"]
[dependency-groups]
test = ["pytest==9.1.1"]
dev = [{include-group = "test"}, "linter==4.0"]
''')
    result = read_inventory(tmp_path, "repo")
    assert {d.name for d in result.dependencies} == {"demo-pkg", "extra-pkg", "builder", "pytest", "linter"}
    assert any("dynamic" in i["reason"] for i in result.issues)
    assert any(i.get("package") == "requests" for i in result.issues)


def test_cyclic_dependency_group_is_reported(tmp_path):
    (tmp_path / "pyproject.toml").write_text('[dependency-groups]\na = [{include-group="b"}]\nb = [{include-group="a"}]\n')
    result = read_inventory(tmp_path, "repo")
    assert any("malformed" in i["reason"] for i in result.issues)


def test_pyproject_private_source_override_blocks_public_lookup(tmp_path):
    (tmp_path / "pyproject.toml").write_text('''
[project]
dependencies = ["private-pkg==1.0"]
[tool.uv.sources]
private-pkg = {git="https://user:secret@example.org/private"}
''')
    (tmp_path / "requirements.txt").write_text("private-pkg==1.0\n")
    result = read_inventory(tmp_path, "repo")
    assert not result.dependencies and "secret" not in json.dumps(result.issues)


def test_package_json_sections_aliases_and_unresolved_specs(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({
        "dependencies": {"exact": "1.2.3", "range": "^2.0.0", "alias": "npm:@scope/real@3.0.0"},
        "devDependencies": {"dev": "4.0.0-beta.1"},
        "optionalDependencies": {"optional": "5.0.0"},
        "peerDependencies": {"peer": "6.0.0", "tag": "latest", "local": "file:../local"},
    }))
    result = read_inventory(tmp_path, "repo")
    assert {d.name for d in result.dependencies} == {"exact", "@scope/real", "dev", "optional", "peer"}
    assert {i.get("package") for i in result.issues} >= {"range", "tag", "local"}


@pytest.mark.parametrize("config", ["npmrc", "overrides"])
def test_npm_source_configuration_prevents_incorrect_public_lookup(tmp_path, config):
    manifest = {"dependencies": {"private": "1.0.0"}}
    if config == "npmrc":
        (tmp_path / ".npmrc").write_text("registry=https://user:secret@private.example\n")
    else:
        manifest["overrides"] = {"private": "npm:replacement@2.0.0"}
    (tmp_path / "package.json").write_text(json.dumps(manifest))
    (tmp_path / "nested").mkdir()
    (tmp_path / "nested/package.json").write_text('{"dependencies":{"private":"1.0.0"}}')
    result = read_inventory(tmp_path, "repo")
    assert not result.dependencies and "secret" not in json.dumps(result.issues)


def test_optional_npm_dependency_overrides_regular_dependency(tmp_path):
    (tmp_path / "package.json").write_text(json.dumps({
        "dependencies": {"demo": "1.0.0"}, "optionalDependencies": {"demo": "2.0.0"}}))
    assert identities(read_inventory(tmp_path, "repo")) == {("demo", "2.0.0", "package.json")}


def test_lock_precedence_and_unrelated_nested_manifest(tmp_path):
    (tmp_path / "package.json").write_text('{"dependencies":{"demo":"^1"}}')
    (tmp_path / "package-lock.json").write_text(json.dumps({"lockfileVersion": 3, "packages": {
        "": {}, "node_modules/demo": {"version": "1.2.3"}, "packages/workspace": {"version": "1.0.0"}}}))
    workspace = tmp_path / "packages/workspace"
    workspace.mkdir(parents=True)
    (workspace / "package.json").write_text('{"dependencies":{"demo":"^1"}}')
    assert not read_inventory(tmp_path, "repo").issues
    other = tmp_path / "unrelated"
    other.mkdir()
    (other / "package.json").write_text('{"dependencies":{"other":"2.0.0"}}')
    result = read_inventory(tmp_path, "repo")
    assert identities(result) == {("demo", "1.2.3", "package-lock.json"), ("other", "2.0.0", "unrelated/package.json")}
    assert result.issues


def test_uv_lock_precedes_adjacent_manifests_and_covers_workspace(tmp_path):
    (tmp_path / "uv.lock").write_text('''version = 1
[[package]]
name = "demo-pkg"
version = "1.2.0"
source = {registry = "https://pypi.org/simple"}
[[package]]
name = "member"
version = "0.1"
source = {editable = "member"}
''')
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies=["demo-pkg>=1"]\n')
    (tmp_path / "requirements.txt").write_text('demo-pkg>=1\n')
    (tmp_path / "member").mkdir()
    (tmp_path / "member/pyproject.toml").write_text('[project]\ndependencies=["demo-pkg>=1"]\n')
    result = read_inventory(tmp_path, "repo")
    assert not result.issues and identities(result) == {("demo-pkg", "1.2.0", "uv.lock")}


class Feeds:
    def osv(self, deps):
        self.queried = [asdict(d) for d in deps]
        return {d.query_key: [{"id": "GHSA-fixture", "database_specific": {"severity": "critical"},
                              "affected": [], "modified": NOW}] for d in deps}

    def github(self, deps):
        return []

    def kev(self):
        return {}

    def sync_cves(self):
        pass


def test_partial_manifest_alerts_persist_and_cannot_pass_upgrade_gate(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    manifest = root / "requirements.txt"
    manifest.write_text("demo-pkg==1.2.0\nunresolved>=2\n")
    store = SecurityStore(tmp_path / "data")
    try:
        store.put("cve_checkpoint", NOW)
        feeds = Feeds()
        run = run_security_check({"repo": root}, {}, store, feeds, NOW)
        scan = store.get("scan:repo")
        assert not run["complete"] and run["emergencies"] == 1
        assert [d["name"] for d in feeds.queried] == ["demo-pkg"]
        report = repository_report(scan)
        assert report["inventory"]["coverage"] == "partial"
        assert report["inventory"]["manifests"] == 1 and report["inventory"]["lockfiles"] == 0
        assert report["findings"][0]["package"]["version_basis"] == "declared"
        assert "declared manifest pin" in render_text(present_report(report_snapshot([scan], run), now=NOW))
        validation = {"inventory_digest": digest(scan["inventory"]), **{k: True for k in (
            "tests_passed", "dependency_resolution_passed", "artifact_verified", "rollback_reviewed")}}
        assert not upgrade_gate(scan, {**scan, "findings": []}, released_at=NOW, now=NOW, validation=validation)["allowed"]
        manifest.write_text("demo-pkg>=1\n")
        run_security_check({"repo": root}, {}, store, feeds, NOW)
        assert not feeds.queried
        assert store.get("scan:repo")["findings"]  # Unpinning cannot silently resolve a finding.
    finally:
        store.close()


def test_malformed_subproject_does_not_hide_valid_manifest_pins(tmp_path):
    (tmp_path / "requirements.txt").write_text("demo-pkg==1.2.0\n")
    (tmp_path / "package.json").write_text("broken")
    result = read_inventory(tmp_path, "repo")
    assert identities(result) == {("demo-pkg", "1.2.0", "requirements.txt")}
    assert any("malformed" in i["reason"] for i in result.issues)


def test_directory_named_like_a_lockfile_cannot_hide_manifest_coverage_gap(tmp_path):
    (tmp_path / "uv.lock").mkdir()
    (tmp_path / "pyproject.toml").write_text('[project]\ndependencies=["demo==1.0"]\n')
    result = read_inventory(tmp_path, "repo")
    assert not result.dependencies
    assert any("regular file" in issue["reason"] for issue in result.issues)
