"""SDK code diff tool: what actually changed in the SDK between two releases.

A changelog says *that* something changed ("feat: add `reasoning` param"); the
SDK's own code says *exactly how*: which functions, parameters and types were
added, renamed or removed. This tool gives the agent that second view for the
one upstream repository the change came from, between the version the
repository pins and the new release.

It uses GitHub's compare API (``GET /repos/{owner}/{repo}/compare/A...B``),
read-only, on a public upstream repository. Called without ``path`` it lists
the changed files (so the agent can see where the change is); called with a
``path`` it returns the diffs of the files under it (so the agent reads only
the parts it needs). Both are capped, since every character is model context.

GitHub's compare lists at most 300 changed files. A long range (an SDK many
releases behind) changes more than that, and the files left out are not the
unimportant ones: once, the folder with a breaking change was missing, the
tool answered "no changed file under it", and the agent reported a breaking
upgrade as safe. So when a comparison hits the cap, the range is split at a
release tag in the middle and each half is compared, recursively, until every
piece fits (``MAX_COMPARISONS`` calls at most). The result says whether the
list is ``complete``, and an incomplete list never claims a folder unchanged.

The upstream repository and its tag naming are fixed when the tool is created
(from the change being analyzed), never chosen by the model, so a prompt
injected through repository code or a changelog cannot point it elsewhere.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import httpx

API = "https://api.github.com"
TIMEOUT_SECONDS = 30.0
# Listing: enough to see where a release's change is, not every file of a
# generated SDK (those can touch hundreds).
MAX_FILES_LISTED = 60
# Diffs returned for one path: about 6,000 tokens of patch text.
MAX_PATCH_CHARS = 24_000
# GitHub's compare API returns at most this many files, without saying so.
GITHUB_FILE_CAP = 300
# Comparisons for one question, when a long range has to be split.
MAX_COMPARISONS = 32
# Files that rarely explain an API change; listed last, never hidden.
LOW_SIGNAL = re.compile(r"(^|/)(tests?|docs?|examples?|\.github|\.stats\.yml)(/|$)|CHANGELOG|\.lock$")


def tag_for(release_tag: str, version: str) -> str:
    """Build another version's tag in the same style as ``release_tag``.

    ``("v3.68.0", "3.36.0")`` -> ``"v3.36.0"``; ``("sdk-v1.20.0", "1.19.0")`` ->
    ``"sdk-v1.19.0"``; ``("3.1.3", "3.0.0")`` -> ``"3.0.0"``. A version the
    model passes with its own ``v`` (``"v3.36.0"``) is accepted too.
    """
    first_digit = re.search(r"\d", release_tag)
    prefix = release_tag[: first_digit.start()] if first_digit else ""
    version = version.strip()
    digit = re.search(r"\d", version)
    return prefix + (version[digit.start():] if digit else version)


def version_key(text: str) -> tuple[int, ...] | None:
    """Numbers of a final release version, e.g. ``"3.36.0"`` -> ``(3, 36, 0)``.

    ``None`` for anything else, including pre-releases (``3.37.0-alpha.1``,
    ``2.0.0rc1``): splitting a range only uses final releases.
    """
    match = re.fullmatch(r"\d+(?:\.\d+)*", text.strip())
    return tuple(int(part) for part in match.group(0).split(".")) if match else None


def create_sdk_diff_tools(
    repository: str,
    release_tag: str,
    *,
    token: str = "",
    client: httpx.Client | None = None,
) -> tuple[Callable[..., dict[str, Any]], ...]:
    """Create the compare tool for one upstream repository and its new release.

    Args:
        repository: The upstream SDK, e.g. ``openai/openai-python`` (from the
            change event, not from the model).
        release_tag: The new release's tag, e.g. ``v3.68.0``; it is the default
            ``to_version`` and sets the tag style for ``from_version``.
        token: Optional GitHub token, for the higher rate limit (5,000 calls an
            hour instead of 60). Any token that can read public repositories.
        client: Injectable for tests (``httpx.MockTransport``).
    """
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    http = client or httpx.Client(timeout=TIMEOUT_SECONDS, headers=headers)

    def compare_sdk_versions(from_version: str, to_version: str = "", path: str = "") -> dict[str, Any]:
        """Show what changed in the upstream SDK's code between two released versions.

        Use this after finding the repository's pinned version, to see exactly
        which functions, parameters and types changed between that version and
        the new release; the changelog only summarizes. First call it without
        ``path`` to list the changed files; then call it again with a ``path``
        (a file or folder from that list, e.g. "src/openai/resources/responses")
        to read those diffs. Cite the returned ``compare_url``.

        Args:
            from_version: The version the repository uses, e.g. "3.36.0".
            to_version: The newer version; defaults to the release being analyzed.
            path: Optional file or folder prefix whose diffs to return.

        Returns:
            ``compare_url``, ``commits`` (how many), ``files_changed`` and either
            ``files`` (path, status, additions, deletions) or ``diffs``
            (path, patch); ``truncated`` says if anything was cut. ``complete``
            is false when GitHub could not list every changed file: then a file
            missing from the list may still have changed. On failure, an
            ``error`` explaining why.
        """
        base = tag_for(release_tag, from_version)
        head = tag_for(release_tag, to_version) if to_version.strip() else release_tag
        compare_url = f"https://github.com/{repository}/compare/{base}...{head}"
        first = compare(base, head)
        if "error" in first:
            return first
        pieces, complete = collect(base, head, first)
        files = merge(pieces)
        result: dict[str, Any] = {
            "compare_url": compare_url,
            "from_tag": base,
            "to_tag": head,
            "commits": sum(piece["commits"] or 0 for piece in pieces),
            "files_changed": len(files),
            "complete": complete,
        }
        if len(pieces) > 1:
            result["compared_in_parts"] = [f"{piece['base']}...{piece['head']}" for piece in pieces]
        if not complete:
            result["note"] = (
                "GitHub listed only part of the changed files, even after splitting the range."
                " A file or folder missing here may still have changed: check the changelog."
            )

        prefix = path.strip().lstrip("/")
        if not prefix:
            # Biggest source changes first; tests, docs and lock files last.
            ordered = sorted(files, key=lambda f: (bool(LOW_SIGNAL.search(f["filename"])), -f.get("changes", 0)))
            result["files"] = [
                {"path": f["filename"], "status": f["status"],
                 "additions": f.get("additions", 0), "deletions": f.get("deletions", 0)}
                for f in ordered[:MAX_FILES_LISTED]
            ]
            result["truncated"] = len(files) > MAX_FILES_LISTED
            return result

        diffs, used, truncated = [], 0, False
        for piece in pieces:
            for f in piece["files"]:
                if not f["filename"].startswith(prefix):
                    continue
                # GitHub omits the patch of very large or binary files.
                patch = f.get("patch") or "(no text diff: file too large or binary)"
                if used + len(patch) > MAX_PATCH_CHARS:
                    patch = patch[: max(0, MAX_PATCH_CHARS - used)] + "\n... (cut)"
                    truncated = True
                diff = {"path": f["filename"], "status": f["status"], "patch": patch}
                if len(pieces) > 1:
                    diff["between"] = f"{piece['base']}...{piece['head']}"
                diffs.append(diff)
                used += len(patch)
                if used >= MAX_PATCH_CHARS:
                    return result | {"diffs": diffs, "truncated": True}
        if not diffs:
            if not complete:
                return result | {"error": (
                    f"{prefix!r} is not in the part of the list GitHub returned; the list is incomplete,"
                    " so this does NOT show it is unchanged. Check the changelog for this range.")}
            return result | {"error": f"no changed file under {prefix!r}; list the files without a path first"}
        return result | {"diffs": diffs, "truncated": truncated}

    # -- helpers, sharing one cache per tool so a listing and its diffs cost one set of calls

    cache: dict[tuple[str, str], dict[str, Any]] = {}
    tags: list[tuple[tuple[int, ...], str]] = []

    def compare(base: str, head: str) -> dict[str, Any]:
        """One call to GitHub's compare API (cached): commits and files, or an error."""
        if (base, head) in cache:
            return cache[(base, head)]
        try:
            response = http.get(f"{API}/repos/{repository}/compare/{base}...{head}", headers=headers)
        except httpx.HTTPError as error:
            return {"error": f"GitHub could not be reached: {type(error).__name__}"}
        if response.status_code == 404:
            return {"error": f"{repository} has no tag {base!r} or {head!r}; check the versions"}
        if response.status_code != 200:
            return {"error": f"GitHub answered {response.status_code} for the comparison"}
        data = response.json()
        cache[(base, head)] = piece = {
            "base": base, "head": head, "commits": data.get("total_commits"), "files": data.get("files") or []}
        return piece

    def release_tags() -> list[tuple[tuple[int, ...], str]]:
        """The upstream's final-release tags in this tag style, oldest first (fetched once)."""
        if not tags:
            prefix = tag_for(release_tag, "")
            try:
                response = http.get(f"{API}/repos/{repository}/git/matching-refs/tags/{prefix}", headers=headers)
            except httpx.HTTPError:
                return tags
            if response.status_code != 200:
                return tags
            for ref in response.json():
                name = ref.get("ref", "").removeprefix("refs/tags/")
                key = version_key(name[len(prefix):]) if name.startswith(prefix) else None
                if key is not None:
                    tags.append((key, name))
            tags.sort()
        return tags

    def middle_tag(base: str, head: str) -> str | None:
        """A release tag halfway between two tags, or None if they are adjacent."""
        prefix = tag_for(release_tag, "")
        low, high = version_key(base[len(prefix):]), version_key(head[len(prefix):])
        if low is None or high is None:
            return None
        between = [name for key, name in release_tags() if low < key < high]
        return between[len(between) // 2] if between else None

    def collect(base: str, head: str, first: dict[str, Any]) -> tuple[list[dict[str, Any]], bool]:
        """Comparisons covering base...head with no piece at GitHub's file cap, oldest first.

        Returns the pieces and whether the file list is complete. A piece that
        still hits the cap (adjacent releases with 300+ files, or the call
        budget spent) is kept as is and makes the list incomplete.
        """
        pieces: list[dict[str, Any]] = []
        complete = True
        budget = [MAX_COMPARISONS - 1]

        def visit(piece: dict[str, Any]) -> None:
            nonlocal complete
            if len(piece["files"]) < GITHUB_FILE_CAP:
                pieces.append(piece)
                return
            middle = middle_tag(piece["base"], piece["head"]) if budget[0] >= 2 else None
            if middle is None:
                complete = False
                pieces.append(piece)
                return
            budget[0] -= 2
            halves = [compare(piece["base"], middle), compare(middle, piece["head"])]
            if any("error" in half for half in halves):
                complete = False
                pieces.append(piece)
                return
            for half in halves:
                visit(half)

        visit(first)
        return pieces, complete

    def merge(pieces: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """One entry per file across the pieces: summed counts, overall status."""
        merged: dict[str, dict[str, Any]] = {}
        for piece in pieces:
            for f in piece["files"]:
                entry = merged.get(f["filename"])
                if entry is None:
                    merged[f["filename"]] = dict(f)
                    continue
                for field in ("additions", "deletions", "changes"):
                    entry[field] = entry.get(field, 0) + f.get(field, 0)
                # Added in an earlier piece stays "added" unless it was removed again.
                if f["status"] == "removed" or entry["status"] != "added":
                    entry["status"] = f["status"]
        return list(merged.values())

    return (compare_sdk_versions,)
