"""Changelog tool: every release note between two versions, breaking changes first.

Why a tool, when ``search_documentation`` can already find changelog chunks:
search returns what matches the query the model happens to write. Over a long
range (an SDK thirty releases behind), one review found the "BREAKING CHANGES"
note of the release in the middle and opened a correct pull request; the next
review of the same code wrote different queries, never saw that note, and
called the upgrade safe. Reading the changelog for the range is deterministic:
the same versions always return the same sections, and breaking changes are
pulled out so they cannot be lost in a long answer.

The file is read from the upstream repository at the new release's tag
through GitHub's contents API (read-only, public). The repository and tag
style are fixed when the tool is created, never chosen by the model, the same
guard as ``compare_sdk_versions``. Text returned is third-party data.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import httpx

from bridgewatch_agent.tools.sdk_diff import API, TIMEOUT_SECONDS, tag_for, version_key

# Where projects keep release notes, in the order tried.
CHANGELOG_FILES = ("CHANGELOG.md", "CHANGES.md", "HISTORY.md", "RELEASES.md", "CHANGELOG.rst", "CHANGES.rst")
# About 8,000 tokens of release notes; breaking changes are kept whole first.
MAX_CHANGELOG_CHARS = 32_000
# A markdown heading ("## [3.68.0](…) (date)", "## v2.9.0", "### 0.28.1 (…)").
HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
# The first version in a heading, and whether it is a pre-release.
VERSION = re.compile(r"v?(\d+(?:\.\d+)+)([-.]?(?:a|b|rc|alpha|beta|dev|pre|preview)\.?\d*)?", re.IGNORECASE)
# A line or sub-heading announcing a breaking change. Removals count: httpx,
# for one, announces breaking changes only under "### Removed".
BREAKING = re.compile(r"breaking|⚠|backwards?[- ]incompatible|\bremoved\b", re.IGNORECASE)


def split_sections(text: str) -> list[tuple[str, bool, str]]:
    """Split a changelog into ``(version, is_prerelease, section text)``, top to bottom.

    The heading level of the first versioned heading is the release level;
    headings at that level or above start a new section, deeper ones
    ("### Features") stay inside it. reStructuredText headings (a title line
    underlined with ``===`` or ``---``) are handled the same way.
    """
    lines = text.splitlines()
    sections: list[tuple[str, bool, str]] = []
    level: int | None = None
    current: tuple[str, bool] | None = None
    body: list[str] = []

    def close() -> None:
        if current is not None:
            sections.append((current[0], current[1], "\n".join(body).strip()))

    for index, line in enumerate(lines):
        match = HEADING.match(line)
        depth, title = (len(match.group(1)), match.group(2)) if match else (None, "")
        if match is None and index + 1 < len(lines) and re.fullmatch(r"(=+|-+)\s*", lines[index + 1]) and line.strip():
            depth, title = (1 if lines[index + 1].startswith("=") else 2), line
        version = VERSION.search(title) if depth is not None else None
        if version is not None and (level is None or depth <= level):
            level = level or depth
            close()
            current, body = (version.group(1), bool(version.group(2))), [line]
            continue
        if depth is not None and level is not None and depth < level:
            # A higher heading without a version ("# Older releases") ends the section.
            close()
            current, body = None, []
            continue
        body.append(line)
    close()
    return sections


def breaking_lines(section: str) -> list[str]:
    """The lines of a section that announce breaking changes.

    Lines that say so themselves, plus every item under a breaking-changes
    sub-heading (until the next heading).
    """
    found: list[str] = []
    under_breaking = False
    for line in section.splitlines()[1:]:
        stripped = line.strip()
        if HEADING.match(line):
            under_breaking = bool(BREAKING.search(line))
            continue
        if not stripped:
            continue
        if under_breaking or BREAKING.search(stripped):
            found.append(stripped)
    return found


def create_changelog_tools(
    repository: str,
    release_tag: str,
    *,
    token: str = "",
    client: httpx.Client | None = None,
) -> tuple[Callable[..., dict[str, Any]], ...]:
    """Create ``read_changelog`` for one upstream repository and its new release.

    Args:
        repository: The upstream SDK, e.g. ``openai/openai-python``.
        release_tag: The new release's tag, e.g. ``v3.68.0``: the file is read
            at this tag, and it sets the tag style.
        token: Optional GitHub token, for the higher rate limit.
        client: Injectable for tests (``httpx.MockTransport``).
    """
    headers = {"Accept": "application/vnd.github.raw", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    http = client or httpx.Client(timeout=TIMEOUT_SECONDS, headers=headers)

    def read_changelog(from_version: str, to_version: str = "") -> dict[str, Any]:
        """Read the upstream changelog's sections for every release in a version range.

        Call this first for a release review, with the version the repository
        uses: it returns every release note after that version up to the new
        one, oldest first, with all breaking changes collected in ``breaking``.
        Check each breaking change against the repository's code.

        Args:
            from_version: The version the repository uses (excluded), e.g. "3.36.0".
            to_version: The newest version to include; defaults to the release being analyzed.

        Returns:
            ``source_url``, ``versions`` (included, oldest first), ``breaking``
            (version and line, for every breaking change in the range),
            ``sections`` (version and text), ``truncated`` if sections were cut.
            On failure, an ``error``: then use search_documentation instead.
        """
        low = version_key(tag_for("", from_version))
        high_text = to_version.strip() or release_tag[len(tag_for(release_tag, "")):]
        high = version_key(tag_for("", high_text))
        if low is None or high is None:
            return {"error": f"versions must look like 3.36.0, got {from_version!r} and {high_text!r}"}

        text, name = "", ""
        for candidate in CHANGELOG_FILES:
            try:
                response = http.get(f"{API}/repos/{repository}/contents/{candidate}",
                                    params={"ref": release_tag}, headers=headers)
            except httpx.HTTPError as error:
                return {"error": f"GitHub could not be reached: {type(error).__name__}"}
            if response.status_code == 200:
                text, name = response.text, candidate
                break
            if response.status_code != 404:
                return {"error": f"GitHub answered {response.status_code} for {candidate}"}
        if not name:
            return {"error": f"{repository} has no changelog file at {release_tag}; use search_documentation"}

        chosen = [
            (version, section) for version, prerelease, section in split_sections(text)
            if not prerelease and (key := version_key(version)) is not None and low < key <= high
        ]
        chosen.sort(key=lambda item: version_key(item[0]))
        result: dict[str, Any] = {
            "source_url": f"https://github.com/{repository}/blob/{release_tag}/{name}",
            "versions": [version for version, _ in chosen],
            "breaking": [{"version": version, "line": line}
                         for version, section in chosen for line in breaking_lines(section)],
        }
        if not chosen:
            return result | {"error": (
                f"no release sections between {from_version} and {high_text} in {name};"
                " use search_documentation")}

        # Breaking changes are always returned whole; sections fill the rest of the budget.
        budget = MAX_CHANGELOG_CHARS - sum(len(item["line"]) for item in result["breaking"])
        sections, truncated = [], False
        for version, section in chosen:
            if budget <= 0:
                truncated = True
                break
            if len(section) > budget:
                section, truncated = section[:budget] + "\n... (cut)", True
            sections.append({"version": version, "text": section})
            budget -= len(section)
        return result | {"sections": sections, "truncated": truncated}

    return (read_changelog,)
