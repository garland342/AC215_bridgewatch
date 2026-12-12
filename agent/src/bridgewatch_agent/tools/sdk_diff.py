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
            (path, patch); ``truncated`` says if anything was cut. On failure,
            an ``error`` explaining why.
        """
        base = tag_for(release_tag, from_version)
        head = tag_for(release_tag, to_version) if to_version.strip() else release_tag
        url = f"{API}/repos/{repository}/compare/{base}...{head}"
        compare_url = f"https://github.com/{repository}/compare/{base}...{head}"
        try:
            response = http.get(url, headers=headers)
        except httpx.HTTPError as error:
            return {"error": f"GitHub could not be reached: {type(error).__name__}"}
        if response.status_code == 404:
            return {"error": f"{repository} has no tag {base!r} or {head!r}; check the versions"}
        if response.status_code != 200:
            return {"error": f"GitHub answered {response.status_code} for the comparison"}
        data = response.json()
        files = data.get("files") or []
        result: dict[str, Any] = {
            "compare_url": compare_url,
            "from_tag": base,
            "to_tag": head,
            "commits": data.get("total_commits"),
            "files_changed": len(files),
        }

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
        for f in files:
            if not f["filename"].startswith(prefix):
                continue
            # GitHub omits the patch of very large or binary files.
            patch = f.get("patch") or "(no text diff: file too large or binary)"
            if used + len(patch) > MAX_PATCH_CHARS:
                patch = patch[: max(0, MAX_PATCH_CHARS - used)] + "\n... (cut)"
                truncated = True
            diffs.append({"path": f["filename"], "status": f["status"], "patch": patch})
            used += len(patch)
            if used >= MAX_PATCH_CHARS:
                truncated = True
                break
        if not diffs:
            return result | {"error": f"no changed file under {prefix!r}; list the files without a path first"}
        return result | {"diffs": diffs, "truncated": truncated}

    return (compare_sdk_versions,)
