"""Tests for read_changelog: release notes for a version range, breaking changes first.

No network: ``httpx.MockTransport`` answers like GitHub's contents API. The
changelog texts copy the three heading styles of real SDKs (openai, pydantic,
httpx) and an RST one.
"""

import httpx

from bridgewatch_agent.tools.changelog import MAX_CHANGELOG_CHARS, create_changelog_tools, split_sections

OPENAI_STYLE = """# Changelog

## Unreleased (next minor)

### Features

* something not released yet

## [3.38.0](https://github.com/openai/openai-python/compare/v3.37.0...v3.38.0) (2026-11-02)

### Features

* **api:** add voices

## [3.37.0](https://github.com/openai/openai-python/compare/v3.36.0...v3.37.0) (2026-11-01)

### ⚠ BREAKING CHANGES

* **api:** question `instructions` can now be a string or a list of parts

### Features

* **api:** typed sideband events

## [3.37.0-alpha.1](https://github.com/openai/openai-python/compare/v3.36.0...v3.37.0-alpha.1) (2026-10-30)

* preview

## [3.36.0](https://github.com/openai/openai-python/compare/v3.35.0...v3.36.0) (2026-10-20)

* **api:** the version the repository uses
"""


def reader(files, seen=None, release="v3.38.0"):
    def handler(request):
        if seen is not None:
            seen.append(str(request.url))
        name = request.url.path.rsplit("/contents/", 1)[1]
        if name in files:
            return httpx.Response(200, text=files[name])
        return httpx.Response(404, json={})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    (read,) = create_changelog_tools("openai/openai-python", release, client=client)
    return read


def test_the_range_excludes_the_pinned_version_and_pre_releases_and_lists_breaking_changes():
    seen = []
    result = reader({"CHANGELOG.md": OPENAI_STYLE}, seen)("3.36.0")
    assert seen == ["https://api.github.com/repos/openai/openai-python/contents/CHANGELOG.md?ref=v3.38.0"]
    assert result["versions"] == ["3.37.0", "3.38.0"]
    assert result["breaking"] == [
        {"version": "3.37.0", "line": "* **api:** question `instructions` can now be a string or a list of parts"}]
    assert result["sections"][0]["text"].startswith("## [3.37.0]")
    assert "typed sideband events" in result["sections"][0]["text"]
    assert result["source_url"] == "https://github.com/openai/openai-python/blob/v3.38.0/CHANGELOG.md"
    assert not result["truncated"]


def test_other_heading_styles_and_files_are_found():
    pydantic_style = "## v2.9.0 (2024-09-05)\n\n### What's Changed\n\n* **Breaking Change:** smart unions\n"
    httpx_style = "# Changelog\n\n## 0.28.0 (28th November, 2024)\n\n### Removed\n\n* `proxies` argument\n"
    rst_style = "Changes\n=======\n\n2.0.0\n-----\n\n- backwards incompatible: drop py2\n\n1.0.0\n-----\n\n- first\n"
    assert reader({"HISTORY.md": pydantic_style}, release="v2.9.0")("2.8.0")["breaking"][0]["version"] == "2.9.0"
    assert reader({"CHANGELOG.md": httpx_style}, release="0.28.0")("0.27.2")["breaking"] == [
        {"version": "0.28.0", "line": "* `proxies` argument"}]
    assert [v for v, _, _ in split_sections(rst_style)] == ["2.0.0", "1.0.0"]
    assert reader({"CHANGES.rst": rst_style}, release="2.0.0")("1.0.0")["breaking"][0]["line"].startswith("- backwards")


def test_long_ranges_keep_every_breaking_change_and_cut_the_sections():
    sections = "".join(
        f"## {v}.0.0\n\n### Breaking changes\n\n* break {v}\n\n### Features\n\n" + "* filler\n" * 2000
        for v in range(2, 8))
    result = reader({"CHANGELOG.md": sections}, release="v7.0.0")("1.0.0")
    assert [b["line"] for b in result["breaking"]] == [f"* break {v}" for v in range(2, 8)]
    assert result["truncated"]
    assert sum(len(s["text"]) for s in result["sections"]) <= MAX_CHANGELOG_CHARS + 20


def test_a_missing_changelog_points_to_search():
    assert "use search_documentation" in reader({})("3.36.0")["error"]


def test_library_changes_come_before_generated_api_notes_which_are_only_counted():
    """Stripe-style: every enum value carries ⚠️; the real break must not be buried."""
    stripe_style = (
        "## 16.0.0 - 2026-09-01\n"
        "* ⚠️ [#1899](https://x/1899) Update generated code\n"
        + "".join(f"  * ⚠️ Add support for new value `v{i}` on enum `Charge.type`\n" for i in range(40))
        + "  * ⚠️ Change type of `Charge.mandate` from `string` to `expandable($Mandate)`\n"
        "  * ⚠️ Remove support for `payto` on `PaymentMethodModifyParams`\n"
        "* ⚠️ [#1920](https://x/1920) Make path parameters positional-only in all service methods\n"
        "## 15.0.0 - 2026-08-01\n"
        "* ⚠️ [#1762](https://x/1762) `StripeObject` no longer inherits from `dict`\n"
        "* ⚠️ Add support for `upi` on `Charge.PaymentMethodDetail`\n"
    )
    result = reader({"CHANGELOG.md": stripe_style}, release="v16.0.0")("14.4.1")
    assert [b["line"].split(") ")[-1] for b in result["breaking"]] == [
        "`StripeObject` no longer inherits from `dict`",  # library changes first, oldest first
        "Make path parameters positional-only in all service methods",
        "* ⚠️ Change type of `Charge.mandate` from `string` to `expandable($Mandate)`",  # then API fields
        "* ⚠️ Remove support for `payto` on `PaymentMethodModifyParams`",
    ]
    assert result["additions_omitted"] == 42  # 40 enum values, a field, "Update generated code"
