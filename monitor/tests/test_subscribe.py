"""Tests for subscribe: dependency files -> integrations -> subscribers.json.

GitHub is replaced by ``httpx.MockTransport`` serving a small fake
repository; nothing touches the network.
"""

import json
from datetime import UTC, datetime

import httpx
import pytest

from bridgewatch_monitor.cli import main
from bridgewatch_monitor.github import GitHubClient
from bridgewatch_monitor.models import Package, Source, Stream
from bridgewatch_monitor.notify import load_subscribers
from bridgewatch_monitor.registries import latest_version
from bridgewatch_monitor.subscribe import (
    SubscribeError,
    discover,
    is_dependency_file,
    parse_dependency_file,
    parse_lock_file,
    subscribe,
)

REPO = "someone/demo-app"
OPENAI = Source(
    id="openai-python", integration="openai", source_kind="sdk_source", repository="openai/openai-python",
    streams=(Stream("releases"),), packages=(Package("pypi", "openai"),),
)
STRIPE = Source(
    id="stripe-openapi", integration="stripe", source_kind="openapi_spec", repository="stripe/openapi",
    streams=(Stream("commits", path="openapi/spec3.json"),),
)
SOURCES = [OPENAI, STRIPE]

FILES = {
    "requirements.txt": "# app\nOpenAI==3.36.1  # pinned\nrequests>=2.31\n-r requirements-dev.txt\n",
    "requirements-dev.txt": "pytest\n",
    "web/package.json": json.dumps({"dependencies": {"react": "19.2.0"}, "devDependencies": {"vite": "^8.0.0"}}),
    "node_modules/openai/package.json": json.dumps({"dependencies": {"left-pad": "1.0.0"}}),
    "app/main.py": "import openai\n",
}


def fake_github(files=FILES, status=200):
    def handler(request):
        path = request.url.path
        if status != 200:
            return httpx.Response(status, json={"message": "Not Found"})
        if path == f"/repos/{REPO}":
            return httpx.Response(200, json={"default_branch": "main"})
        if path == f"/repos/{REPO}/git/trees/main":
            tree = [{"path": name, "type": "blob"} for name in files] + [{"path": "app", "type": "tree"}]
            return httpx.Response(200, json={"sha": "a" * 40, "tree": tree, "truncated": False})
        name = path.removeprefix(f"/repos/{REPO}/contents/")
        assert request.url.params["ref"] == "a" * 40  # files are read at the listed commit
        return httpx.Response(200, content=files[name].encode())

    return GitHubClient("token", transport=httpx.MockTransport(handler))


# -- parsing ----------------------------------------------------------------------


def test_requirements_names_are_normalized_with_exact_pins_only():
    found = parse_dependency_file("r.txt", "OpenAI[datalib]==3.36.1; python_version>'3.9'\nRequests_OAuth>=1\n"
                                           "-e .\nhttps://example.com/pkg.whl\n# openai==9\n")
    assert [(d.name, d.pinned) for d in found] == [("openai", "3.36.1"), ("requests-oauth", None)]


def test_pyproject_reads_project_extras_groups_and_poetry():
    text = """
[project]
dependencies = ["openai==3.30.0", "httpx>=0.28"]
[project.optional-dependencies]
cli = ["rich"]
[dependency-groups]
dev = ["pytest"]
[tool.poetry.dependencies]
python = "^3.12"
Stripe = "12.0.0"
"""
    found = parse_dependency_file("pyproject.toml", text)
    assert [(d.name, d.pinned) for d in found] == [
        ("openai", "3.30.0"), ("httpx", None), ("rich", None), ("pytest", None), ("stripe", "12.0.0")]


def test_package_json_and_unreadable_files():
    found = parse_dependency_file("package.json", json.dumps({"dependencies": {"openai": "5.1.0", "zod": "^3"}}))
    assert [(d.ecosystem, d.name, d.pinned) for d in found] == [("npm", "openai", "5.1.0"), ("npm", "zod", None)]
    assert parse_dependency_file("package.json", "{oops") == []
    assert parse_dependency_file("pyproject.toml", "[broken") == []


def test_vendored_and_unrelated_files_are_skipped():
    assert is_dependency_file("requirements-dev.txt") and is_dependency_file("svc/pyproject.toml")
    assert not is_dependency_file("node_modules/x/package.json")
    assert not is_dependency_file(".venv/lib/pyproject.toml")
    assert not is_dependency_file("docs/requirements.md")


# -- discovery and subscription --------------------------------------------------------


def test_discovery_matches_packages_to_integrations():
    discovery = discover(REPO, SOURCES, fake_github())
    assert (discovery.branch, discovery.commit) == ("main", "a" * 40)
    assert discovery.files == ["requirements-dev.txt", "requirements.txt", "web/package.json"]
    (openai,) = discovery.integrations["openai"]
    assert (openai.name, openai.pinned, openai.path) == ("openai", "3.36.1", "requirements.txt")
    assert sorted(d.name for d in discovery.unmonitored) == ["pytest", "react", "requests", "vite"]


def test_subscribe_writes_a_valid_entry_and_keeps_since_on_update(tmp_path):
    path = tmp_path / "subscribers.json"
    discovery = discover(REPO, SOURCES, fake_github())

    entry = subscribe(discovery, SOURCES, delivery="hosted", path=path, now=datetime(2026, 12, 1, 9, tzinfo=UTC))
    assert entry["integrations"] == ["openai"] and entry["since"] == "2026-12-01T09:00:00Z"
    assert "openai==3.36.1 (requirements.txt)" in entry["notes"]
    (loaded,) = load_subscribers(SOURCES, path)
    assert loaded.delivery == "hosted"

    # Re-subscribing later (e.g. after a dependency change) must not move "since".
    again = subscribe(discovery, SOURCES, delivery="dispatch", path=path, now=datetime(2026, 12, 9, tzinfo=UTC))
    assert again["since"] == "2026-12-01T09:00:00Z" and again["delivery"] == "dispatch"
    assert len(json.loads(path.read_text())["subscribers"]) == 1


def test_since_can_be_set_explicitly(tmp_path, cli):
    assert main([*cli, "--since", "2026-11-26"]) == 0
    (loaded,) = load_subscribers(SOURCES, tmp_path / "subscribers.json")
    assert loaded.since == "2026-11-26T00:00:00Z"


def test_other_subscribers_are_kept(tmp_path):
    path = tmp_path / "subscribers.json"
    other = {"repository": "x/y", "integrations": ["stripe"], "since": "2026-11-01T00:00:00Z"}
    path.write_text(json.dumps({"subscribers": [other]}))
    subscribe(discover(REPO, SOURCES, fake_github()), SOURCES, delivery="hosted", path=path)
    assert [e["repository"] for e in json.loads(path.read_text())["subscribers"]] == ["x/y", REPO]


def test_a_repository_without_monitored_packages_is_not_subscribed(tmp_path):
    discovery = discover(REPO, SOURCES, fake_github({"requirements.txt": "flask\n"}))
    with pytest.raises(SubscribeError, match="no package BridgeWatch monitors"):
        subscribe(discovery, SOURCES, delivery="hosted", path=tmp_path / "subscribers.json")
    assert not (tmp_path / "subscribers.json").exists()


# -- command ------------------------------------------------------------------------------


@pytest.fixture
def cli(monkeypatch, tmp_path):
    monkeypatch.setattr("bridgewatch_monitor.cli.load_sources", lambda: SOURCES)
    monkeypatch.setattr("bridgewatch_monitor.cli.GitHubClient", lambda token: fake_github())
    return ["subscribe", REPO, "--subscribers", str(tmp_path / "subscribers.json")]


def test_command_dry_run_reports_and_changes_nothing(cli, tmp_path, capsys):
    assert main([*cli, "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "monitored  openai: openai==3.36.1 in requirements.txt" in out and "not monitored yet: pytest" in out
    assert not (tmp_path / "subscribers.json").exists()


def test_command_subscribes(cli, tmp_path, capsys):
    assert main(cli) == 0
    assert "Subscribed to openai since" in capsys.readouterr().out
    assert len(load_subscribers(SOURCES, tmp_path / "subscribers.json")) == 1


def test_command_reports_an_unreadable_repository(monkeypatch, cli, capsys):
    monkeypatch.setattr("bridgewatch_monitor.cli.GitHubClient", lambda token: fake_github(status=404))
    assert main(cli) == 1
    assert "404" in capsys.readouterr().err



def test_subscribe_records_the_lowest_exact_pin_and_omits_unpinned(tmp_path):
    files = {"requirements.txt": "openai==3.36.1\n", "svc/requirements.txt": "openai==3.30.0\n"}
    entry = subscribe(discover(REPO, SOURCES, fake_github(files)), SOURCES, delivery="hosted",
                      path=tmp_path / "a.json")
    assert entry["versions"] == {"openai": "3.30.0"}  # the oldest version in use

    files["svc/requirements.txt"] = "openai>=3\n"  # unknown version: never skip
    entry = subscribe(discover(REPO, SOURCES, fake_github(files)), SOURCES, delivery="hosted",
                      path=tmp_path / "b.json")
    assert "versions" not in entry



AXIOS = Source(
    id="axios", integration="axios", source_kind="sdk_source", repository="axios/axios",
    streams=(Stream("releases", tag_prefix="v"),), packages=(Package("npm", "axios"),),
)
VERSION_SOURCES = [OPENAI, AXIOS]


# -- lock files -------------------------------------------------------------------


@pytest.mark.parametrize("path, text, expected", [
    ("uv.lock", '[[package]]\nname = "openai"\nversion = "3.40.0"\n\n[[package]]\nname = "httpx"\nversion = "0.28.1"\n',
     {("pypi", "openai"): "3.40.0", ("pypi", "httpx"): "0.28.1"}),
    ("poetry.lock", '[[package]]\nname = "OpenAI"\nversion = "3.41.0"\n', {("pypi", "openai"): "3.41.0"}),
    ("Pipfile.lock", json.dumps({"default": {"openai": {"version": "==3.42.0"}}, "develop": {}}),
     {("pypi", "openai"): "3.42.0"}),
    ("web/package-lock.json",
     json.dumps({"packages": {"": {}, "node_modules/axios": {"version": "1.7.2"},
                              "node_modules/x/node_modules/axios": {"version": "1.6.0"}}}),
     {("npm", "axios"): "1.6.0"}),  # nested copies: the oldest wins
    ("package-lock.json", json.dumps({"dependencies": {"axios": {"version": "1.5.0"}}}), {("npm", "axios"): "1.5.0"}),
    ("yarn.lock", '# yarn\n"axios@^1.6.0", axios@^1.7.0:\n  version "1.7.2"\n  resolved "x"\n',
     {("npm", "axios"): "1.7.2"}),
    ("yarn.lock", '"@scope/pkg@npm:^2.0.0":\n  version: 2.1.0\n', {("npm", "@scope/pkg"): "2.1.0"}),
    ("pnpm-lock.yaml", "packages:\n  /axios@1.7.2:\n    resolution: {}\n  '@scope/pkg@3.0.0(peer@1.0.0)':\n",
     {("npm", "axios"): "1.7.2", ("npm", "@scope/pkg"): "3.0.0"}),
    ("uv.lock", "not = [valid toml", {}),
    ("package-lock.json", "{broken", {}),
])
def test_parse_lock_file(path, text, expected):
    assert parse_lock_file(path, text) == expected


def test_a_lock_file_supplies_the_version_of_an_unpinned_package(tmp_path):
    files = {"requirements.txt": "openai>=3\nhttpx\n",
             "uv.lock": '[[package]]\nname = "openai"\nversion = "3.40.0"\n[[package]]\nname = "httpx"\nversion = "0.28.1"\n'}
    discovery = discover(REPO, VERSION_SOURCES, fake_github(files))
    entry = subscribe(discovery, VERSION_SOURCES, delivery="hosted", path=tmp_path / "s.json")
    assert entry["versions"] == {"openai": "3.40.0"}  # httpx is in the lock file but not watched
    assert "assumed" not in entry


# -- assumed versions ----------------------------------------------------------------


def test_unknown_versions_are_assumed_latest_and_kept_on_later_discoveries(tmp_path):
    files = {"requirements.txt": "openai\n"}
    path = tmp_path / "s.json"
    entry = subscribe(discover(REPO, VERSION_SOURCES, fake_github(files), latest=lambda e, n: "3.60.0"),
                      VERSION_SOURCES, delivery="hosted", path=path)
    assert entry["versions"] == {"openai": "3.60.0"} and entry["assumed"] == ["openai"]

    # A later push re-runs discovery after a new release: the assumption stays
    # "latest when it connected", so 3.61.0 still counts as an upgrade.
    entry = subscribe(discover(REPO, VERSION_SOURCES, fake_github(files), latest=lambda e, n: "3.61.0"),
                      VERSION_SOURCES, delivery="hosted", path=path)
    assert entry["versions"] == {"openai": "3.60.0"} and entry["assumed"] == ["openai"]

    # Pinning it later replaces the assumption.
    files["requirements.txt"] = "openai==3.55.0\n"
    entry = subscribe(discover(REPO, VERSION_SOURCES, fake_github(files), latest=lambda e, n: "3.61.0"),
                      VERSION_SOURCES, delivery="hosted", path=path)
    assert entry["versions"] == {"openai": "3.55.0"} and "assumed" not in entry
    assert load_subscribers(VERSION_SOURCES, path)  # still a valid file


def test_a_failed_lookup_leaves_the_version_unknown(tmp_path):
    discovery = discover(REPO, VERSION_SOURCES, fake_github({"requirements.txt": "openai\n"}), latest=lambda e, n: None)
    entry = subscribe(discovery, VERSION_SOURCES, delivery="hosted", path=tmp_path / "s.json")
    assert "versions" not in entry and "assumed" not in entry


def test_latest_version_reads_pypi_and_npm_and_skips_prereleases():
    answers = {
        "/pypi/openai/json": {"info": {"version": "3.68.0"}},
        "/pypi/beta/json": {"info": {"version": "2.0.0b1"}},
        "/@scope%2Fpkg/latest": {"version": "1.2.3"},
    }

    def handler(request):
        body = answers.get(request.url.raw_path.decode())
        return httpx.Response(200, json=body) if body else httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert latest_version("pypi", "openai", client=client) == "3.68.0"
    assert latest_version("pypi", "beta", client=client) is None
    assert latest_version("npm", "@scope/pkg", client=client) == "1.2.3"
    assert latest_version("pypi", "missing", client=client) is None
    assert latest_version("cargo", "serde", client=client) is None
