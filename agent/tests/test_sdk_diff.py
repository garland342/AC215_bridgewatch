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

    assert [t.__name__ for t in upstream_tools(Envelope())] == [
        "read_changelog", "compare_sdk_versions", "check_package_versions"]
    Event.stream, Event.source_kind = "commits", "openapi_spec"
    assert upstream_tools(Envelope()) == ()


# -- long ranges: GitHub lists at most 300 files per comparison --------------------


def capped_tool(pieces, tags=("v1.0.0", "v1.1.0", "v1.2.0", "v1.3.0", "v1.4.0", "v1.3.0-alpha.1")):
    """A tool whose GitHub answers ``pieces[(base, head)]`` file lists; records the calls."""
    calls = []

    def handler(request):
        url = str(request.url)
        calls.append(url)
        if "/git/matching-refs/tags/v" in url:
            return httpx.Response(200, json=[{"ref": f"refs/tags/{name}"} for name in tags])
        base, head = url.rsplit("/compare/", 1)[1].split("...")
        files = pieces.get((base, head))
        if files is None:
            return httpx.Response(404, json={})
        return httpx.Response(200, json={"total_commits": 3, "files": files})

    (compare,) = create_sdk_diff_tools(
        "openai/openai-python", "v1.4.0", client=httpx.Client(transport=httpx.MockTransport(handler)))
    return compare, calls


def files(prefix, count):
    return [{"filename": f"{prefix}/f{i}.py", "status": "modified", "additions": 1, "deletions": 0,
             "changes": 1, "patch": f"+{prefix} {i}"} for i in range(count)]


def test_a_capped_range_is_split_at_a_middle_release_until_every_part_fits():
    # The whole range hits the cap and its list leaves out src/live entirely,
    # as GitHub did for openai 3.36.0...3.68.0.
    compare, calls = capped_tool({
        ("v1.0.0", "v1.4.0"): files("src/other", 300),
        ("v1.0.0", "v1.2.0"): files("src/live", 2) + files("src/other", 100),
        ("v1.2.0", "v1.4.0"): files("src/other", 150),
    })
    listing = compare("1.0.0")
    assert listing["complete"] is True
    assert listing["compared_in_parts"] == ["v1.0.0...v1.2.0", "v1.2.0...v1.4.0"]
    # src/other/f0..f99 appear in both halves and are merged, not double-listed.
    assert listing["files_changed"] == 152
    assert listing["commits"] == 6

    diffs = compare("1.0.0", path="src/live")
    assert [d["path"] for d in diffs["diffs"]] == ["src/live/f0.py", "src/live/f1.py"]
    assert diffs["diffs"][0]["between"] == "v1.0.0...v1.2.0"
    # The listing and the diffs shared one set of calls (the cache), and the
    # pre-release tag was never used as a split point.
    assert len([c for c in calls if "/compare/" in c]) == 3
    assert not any("alpha" in c for c in calls)


def test_a_list_that_stays_capped_never_claims_a_folder_unchanged():
    # Adjacent releases with 300+ files cannot be split further.
    compare, _ = capped_tool({("v1.3.0", "v1.4.0"): files("src/other", 300)})
    result = compare("1.3.0", path="src/live")
    assert result["complete"] is False
    assert "does NOT show it is unchanged" in result["error"]
    assert "changelog" in result["note"]


def test_a_short_range_is_one_call_and_complete():
    compare, calls = capped_tool({("v1.3.0", "v1.4.0"): files("src/live", 5)})
    result = compare("1.3.0")
    assert result["complete"] is True and "compared_in_parts" not in result
    assert len(calls) == 1
