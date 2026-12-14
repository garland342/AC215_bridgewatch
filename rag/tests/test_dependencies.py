import json

import psycopg
import pytest
from fastapi.testclient import TestClient

from bridgewatch_rag import config, dependencies
from bridgewatch_rag.dependencies import build_query, extract_dependencies
from bridgewatch_rag.main import app, get_versions_connection

PYPROJECT = """
[project]
dependencies = ["httpx>=0.27,<1", "Pydantic_Core (>=2.0)", "rich; python_version >= '3.12'"]

[project.optional-dependencies]
docs = ["mkdocs==1.6.0"]

[dependency-groups]
dev = ["pytest>=8", {include-group = "docs"}]

[tool.poetry.dependencies]
python = "^3.12"
stripe = {version = "^9.0"}
"""


def write(root, files):
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def by_name(found):
    return {(item.ecosystem, item.name): item for item in found}


def test_requirements_pins_and_skips_options(tmp_path):
    write(tmp_path, {
        "app/requirements.txt": "# comment\nopenai==3.36.1  # pinned\n-r base.txt\n--index-url x\n"
        "requests>=2.31\nflask\ngit+https://example.com/x.git\n",
    })
    found = by_name(extract_dependencies(tmp_path))
    assert set(found) == {("pypi", "openai"), ("pypi", "requests"), ("pypi", "flask")}
    openai = found[("pypi", "openai")]
    assert (openai.version, openai.pinned, openai.manifest) == ("3.36.1", True, "app/requirements.txt")
    assert (found[("pypi", "requests")].version, found[("pypi", "requests")].pinned) == ("2.31", False)
    assert found[("pypi", "flask")].version is None


def test_pyproject_sections_and_name_normalization(tmp_path):
    write(tmp_path, {"pyproject.toml": PYPROJECT})
    found = by_name(extract_dependencies(tmp_path))
    assert set(name for _, name in found) == {"httpx", "pydantic-core", "rich", "mkdocs", "pytest", "stripe"}
    # The lower bound, not the upper one.
    assert found[("pypi", "httpx")].version == "0.27"
    assert found[("pypi", "stripe")].version == "9.0"
    assert found[("pypi", "mkdocs")].pinned is True


def test_package_json_and_ignored_directories(tmp_path):
    write(tmp_path, {
        "web/package.json": json.dumps({
            "dependencies": {"react": "^19.2.8", "local": "file:../local"},
            "devDependencies": {"vite": "8.3.0"},
        }),
        "web/node_modules/left-pad/package.json": json.dumps({"dependencies": {"nope": "1.0.0"}}),
        "broken/package.json": "{not json",
    })
    found = by_name(extract_dependencies(tmp_path))
    assert set(found) == {("npm", "react"), ("npm", "vite")}
    assert found[("npm", "react")].version == "19.2.8" and not found[("npm", "react")].pinned
    assert found[("npm", "vite")].pinned


def test_pinned_declaration_wins(tmp_path):
    write(tmp_path, {"pyproject.toml": '[project]\ndependencies = ["openai>=3"]\n', "requirements.txt": "openai==3.36.1\n"})
    [openai] = extract_dependencies(tmp_path)
    assert (openai.version, openai.manifest) == ("3.36.1", "requirements.txt")


def test_latest_versions_feed_the_query(tmp_path):
    write(tmp_path, {"requirements.txt": "openai==3.36.1\nunknown-pkg\n", "web/package.json": json.dumps({"dependencies": {"openai": "^4.0.0"}})})
    latest = {("pypi", "openai"): "3.49.0"}
    found = by_name(extract_dependencies(tmp_path, latest_versions=latest))
    assert found[("pypi", "openai")].query == (
        "Are there any code breaking changes in openai between version 3.36.1 and the latest version 3.49.0?"
    )
    # Same name, other ecosystem: openai-python's versions say nothing about the npm package.
    assert found[("npm", "openai")].latest_version is None
    assert found[("pypi", "unknown-pkg")].query == (
        "Are there any code breaking changes in unknown-pkg between the version in use and the latest version?"
    )


def test_build_query_without_versions(tmp_path):
    write(tmp_path, {"requirements.txt": "stripe==9.0\n"})
    [stripe] = extract_dependencies(tmp_path)
    assert stripe.latest_version is None
    assert stripe.query == build_query(stripe)


class FakeConnection:
    """Answers LATEST_VERSIONS_SQL with fixed rows and records the parameters."""

    def __init__(self, rows=(), error=None):
        self.rows, self.error, self.calls = list(rows), error, []

    def cursor(self, row_factory=None):
        connection = self

        class Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params):
                if connection.error:
                    raise connection.error
                connection.calls.append((sql, params))
                return self

            def fetchall(self):
                return connection.rows

        return Cursor()


def row(name, version, ecosystem="pypi"):
    return {"ecosystem": ecosystem, "name": name, "version": version}


def test_ingested_latest_versions_compares_numerically():
    connection = FakeConnection([
        row("openai", "3.9.0"), row("openai", "3.49.0"), row("openai", "3.10.2"),
        row("Some_Pkg", "1.0"), row("left-pad", "1.3.0", "npm"),
    ])
    latest = dependencies.ingested_latest_versions(connection, tenant="t", collections=["upstream-monitor"])
    assert latest == {("pypi", "openai"): "3.49.0", ("pypi", "some-pkg"): "1.0", ("npm", "left-pad"): "1.3.0"}
    sql, params = connection.calls[0]
    assert params == {"tenant": "t", "collections": ["upstream-monitor"]}
    # Prereleases are filtered in SQL: only plain numeric versions qualify.
    assert "~ '^[0-9]+(\\.[0-9]+)*$'" in sql


def endpoint_client(tmp_path, monkeypatch, connection):
    monkeypatch.setattr(config, "REPO_STORAGE_DIR", tmp_path)
    app.dependency_overrides[get_versions_connection] = lambda: connection
    return TestClient(app)


@pytest.fixture(autouse=True)
def clear_overrides():
    yield
    app.dependency_overrides.clear()


REPO_ID = "a" * 32


def test_dependencies_endpoint_uses_ingested_versions(tmp_path, monkeypatch):
    write(tmp_path / REPO_ID / "src", {"demo/requirements.txt": "openai==3.36.1\nstripe==9.0\n"})
    client = endpoint_client(tmp_path, monkeypatch, FakeConnection([row("openai", "3.49.0")]))

    body = client.get(f"/repos/{REPO_ID}/dependencies").json()
    assert body["versions_from"] == config.MONITOR_COLLECTION and body["versions_error"] is None
    found = {item["name"]: item for item in body["dependencies"]}
    assert found["openai"]["latest_version"] == "3.49.0" and "3.49.0" in found["openai"]["query"]
    assert found["stripe"]["latest_version"] is None  # no monitored source declares it
    assert client.get("/repos/" + "0" * 32 + "/dependencies").status_code == 404


@pytest.mark.parametrize("connection", [None, FakeConnection(error=psycopg.OperationalError("down"))])
def test_dependencies_endpoint_degrades_without_the_database(tmp_path, monkeypatch, connection):
    write(tmp_path / REPO_ID / "src", {"requirements.txt": "openai==3.36.1\n"})
    body = endpoint_client(tmp_path, monkeypatch, connection).get(f"/repos/{REPO_ID}/dependencies").json()
    assert body["versions_error"] == "documentation database unavailable"
    [openai] = body["dependencies"]
    assert openai["version"] == "3.36.1" and openai["latest_version"] is None


@pytest.mark.live
def test_live_ingested_versions_include_openai():
    from bridgewatch_rag import retrieval

    with retrieval.connect() as connection:
        latest = dependencies.ingested_latest_versions(
            connection, tenant=config.TENANT_ID, collections=[config.MONITOR_COLLECTION]
        )
    # Needs monitored documents tagged with packages (scripts/tag_packages.py or a fresh ingest).
    assert ("pypi", "openai") in latest


def test_tag_packages_reads_the_real_registry():
    import tag_packages
    from common import ROOT

    # The registry grows as sources are added; check a known entry and the shape, not the whole list.
    declared = tag_packages.declared_packages(ROOT / "monitor/sources.json")
    assert declared["openai/openai-python"] == [{"ecosystem": "pypi", "name": "openai"}]
    assert declared["stripe/stripe-python"] == [{"ecosystem": "pypi", "name": "stripe"}]
    assert all(
        isinstance(packages, list) and all({"ecosystem", "name"} <= set(p) for p in packages)
        for packages in declared.values()
    )
