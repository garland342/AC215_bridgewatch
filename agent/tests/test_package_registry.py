"""Tests for check_package_versions: PyPI/npm JSON APIs, compared for the model.

No network: ``httpx.MockTransport`` answers like the registries and records URLs.
"""

import httpx
import pytest

from bridgewatch_agent.tools.package_registry import create_package_registry_tools


def pypi(version, requires_python, requires_dist, yanked=False):
    return {"info": {"version": version, "requires_python": requires_python, "requires_dist": requires_dist,
                     "yanked": yanked, "yanked_reason": "broken wheel" if yanked else None},
            "urls": [{"upload_time_iso_8601": f"2026-0{version[2]}-01T00:00:00Z"}]}


PAGES = {
    "https://pypi.org/pypi/openai/json": {"info": {"version": "3.68.0"}},
    "https://pypi.org/pypi/openai/3.36.0/json": pypi(
        "3.36.0", ">=3.8", ["httpx<1,>=0.23.0", "anyio<5,>=3.5.0", "numpy>=1; extra == \"datalib\""]),
    "https://pypi.org/pypi/openai/3.68.0/json": pypi(
        "3.68.0", ">=3.9", ["httpx<1,>=0.28.0", "jiter<1,>=0.4.0", "numpy>=1; extra == \"datalib\""], yanked=True),
    "https://registry.npmjs.org/@anthropic-ai%2Fsdk/latest": {"version": "1.20.0"},
    "https://registry.npmjs.org/@anthropic-ai%2Fsdk/1.19.0": {"version": "1.19.0", "engines": {"node": ">=18"}},
    "https://registry.npmjs.org/@anthropic-ai%2Fsdk/1.20.0": {
        "version": "1.20.0", "engines": {"node": ">=20"}, "dependencies": {"zod": "^3.25"},
        "deprecated": "use 1.20.1"},
}


def tool(seen=None, status=None):
    def handler(request):
        url = str(request.url)
        if seen is not None:
            seen.append(url)
        if status:
            return httpx.Response(status)
        return httpx.Response(200, json=PAGES[url]) if url in PAGES else httpx.Response(404)
    (check,) = create_package_registry_tools(client=httpx.Client(transport=httpx.MockTransport(handler)))
    return check


def test_pypi_versions_are_compared_and_latest_is_the_default():
    result = tool()("pypi", "openai", "v3.36.0")
    assert result["latest"] == "3.68.0" and result["to"]["version"] == "3.68.0"
    changes = result["changes"]
    assert changes["runtime"] == {"from": ">=3.8", "to": ">=3.9"}
    assert changes["dependencies_added"] == ["jiter<1,>=0.4.0"]
    assert changes["dependencies_removed"] == ["anyio<5,>=3.5.0"]
    assert changes["dependencies_changed"] == [{"from": "httpx<1,>=0.23.0", "to": "httpx<1,>=0.28.0"}]
    assert result["from"]["optional_dependencies"] == 1  # extras are counted, not diffed
    assert result["to"]["yanked"] and result["to"]["yanked_reason"] == "broken wheel"


def test_scoped_npm_packages_work():
    seen = []
    result = tool(seen)("npm", "@anthropic-ai/sdk", "1.19.0", "1.20.0")
    assert "https://registry.npmjs.org/@anthropic-ai%2Fsdk/1.20.0" in seen
    assert result["changes"]["runtime"] == {"from": ">=18", "to": ">=20"}
    assert result["changes"]["dependencies_added"] == ["zod@^3.25"]
    assert result["to"]["deprecated"] == "use 1.20.1"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("cargo", "serde", "1.0"), "must be"),
        (("pypi", "../etc", "1.0"), "not a valid pypi package name"),
        (("npm", "Bad Name", "1.0"), "not a valid npm package name"),
        (("pypi", "openai", "1.0/../x"), "not a valid version"),
        (("pypi", "openai", "9.9.9"), "not found"),
    ],
)
def test_bad_input_is_refused_before_or_by_the_registry(args, message):
    seen = []
    result = tool(seen)(*args)
    assert message in result["error"]
    if "valid" in message or "must be" in message:
        assert seen == []  # refused without any request


def test_registry_errors_are_explained():
    assert "503" in tool(status=503)("pypi", "openai", "3.36.0")["error"]
