"""Tests for compare_sdk_versions: GitHub's compare API, trimmed for the model.

No network: ``httpx.MockTransport`` answers like GitHub and records the URL.
"""

import httpx
import pytest

from bridgewatch_agent.hosted import upstream_tools
from bridgewatch_agent.tools.sdk_diff import MAX_PATCH_CHARS, create_sdk_diff_tools, tag_for

FILES = [
    {"filename": "tests/test_responses.py", "status": "modified", "additions": 90, "deletions": 1, "changes": 91,
     "patch": "+test"},
    {"filename": "src/openai/resources/responses.py", "status": "modified", "additions": 40, "deletions": 5,
     "changes": 45, "patch": "@@ -1 +1 @@\n-def create(model)\n+def create(model, reasoning=None)"},
    {"filename": "src/openai/types/reasoning.py", "status": "added", "additions": 20, "deletions": 0,
     "changes": 20, "patch": "+class Reasoning: ..."},
]


def tool(status=200, files=FILES, seen=None, release="v3.68.0"):
    def handler(request):
        if seen is not None:
            seen.append(str(request.url))
        return httpx.Response(status, json={"total_commits": 7, "files": files})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    (compare,) = create_sdk_diff_tools("openai/openai-python", release, client=client)
    return compare


@pytest.mark.parametrize(
    ("release", "version", "tag"),
    [("v3.68.0", "3.36.0", "v3.36.0"), ("v3.68.0", "v3.36.0", "v3.36.0"),
     ("sdk-v1.20.0", "1.19.0", "sdk-v1.19.0"), ("3.1.3", "3.0.0", "3.0.0")],
)
def test_versions_become_tags_in_the_release_style(release, version, tag):
    assert tag_for(release, version) == tag


def test_listing_puts_source_changes_first_and_uses_the_pinned_version():
    seen = []
    result = tool(seen=seen)("3.36.0")
    assert seen == ["https://api.github.com/repos/openai/openai-python/compare/v3.36.0...v3.68.0"]
    assert result["compare_url"] == "https://github.com/openai/openai-python/compare/v3.36.0...v3.68.0"
    assert [f["path"] for f in result["files"]] == [
        "src/openai/resources/responses.py", "src/openai/types/reasoning.py", "tests/test_responses.py"]
    assert result["commits"] == 7 and result["files_changed"] == 3 and not result["truncated"]


def test_a_path_returns_only_those_diffs():
    result = tool()("3.36.0", path="src/openai/resources")
    assert [d["path"] for d in result["diffs"]] == ["src/openai/resources/responses.py"]
    assert "reasoning=None" in result["diffs"][0]["patch"]


def test_long_diffs_are_cut_and_say_so():
    big = [{"filename": f"src/f{i}.py", "status": "modified", "changes": 1, "patch": "x" * 10_000} for i in range(5)]
    result = tool(files=big)("1.0.0", path="src")
    assert sum(len(d["patch"]) for d in result["diffs"]) <= MAX_PATCH_CHARS + 20
    assert result["truncated"]


def test_errors_are_explained_not_raised():
    assert "no tag" in tool(status=404)("9.9.9")["error"]
    assert "403" in tool(status=403)("3.36.0")["error"]
    assert "list the files" in tool()("3.36.0", path="nowhere/")["error"]


def test_only_sdk_releases_get_the_tool():
    class Event:
        stream, source_kind, repository, ref = "releases", "sdk_source", "openai/openai-python", "v3.68.0"

    class Envelope:
        event = Event()

    assert [t.__name__ for t in upstream_tools(Envelope())] == ["compare_sdk_versions", "check_package_versions"]
    Event.stream, Event.source_kind = "commits", "openapi_spec"
    assert upstream_tools(Envelope()) == ()
