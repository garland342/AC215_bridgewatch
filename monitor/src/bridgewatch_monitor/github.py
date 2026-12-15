"""Talk to GitHub's REST API.

This is the only module that makes network requests. ``check.py`` asks it
"what are this stream's latest commits / releases?" and gets back plain
dataclasses (``Commit``, ``Release``) plus the numbers a ``PollRecord`` needs.
Everything GitHub-specific lives here: headers, ETags, pagination, retries,
rate limits and the shape of GitHub's JSON. Deciding what is *new* (baseline,
duplicates, gaps) is ``check.py``'s job, not this module's.

``backfill`` uses the same two endpoints through ``history_commits`` and
``history_releases``, which read a stream's whole history instead of only
what changed since the last check.

``manifest`` uses a third: ``GET /repos/{owner}/{repo}/contents/{path}?ref=...``
(``list_directory``), which lists a folder as it was at a commit or tag,
with each file's blob hash.

``notify`` is the only writer: ``POST /repos/{owner}/{repo}/dispatches``
(``dispatch``) starts workflows in a subscribed repository, with a separate
token that has write access.

Two endpoints are used for polling:

- ``GET /repos/{owner}/{repo}/commits?path=...``: commits touching one path,
  newest first. GitHub filters by a single path per request, which is why
  each commits stream watches exactly one path.
- ``GET /repos/{owner}/{repo}/releases``: published releases, newest first.

Conditional requests. Each response carries an ``ETag``, a fingerprint of its
content. Sending it back as ``If-None-Match`` lets GitHub answer
``304 Not Modified`` with an empty body when nothing changed. With a token, a
304 does not count against the hourly rate limit (without one it still does).

Cost accounting. ``ListResult.bytes`` is what actually crossed the network:
the compressed (gzip) response bodies, summed over every request the call
made, including retries. That is the "bytes transferred" the ML evaluation
compares between polling schedules.
"""

import json
import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

logger = logging.getLogger(__name__)

API_URL = "https://api.github.com"

# Pinned so a future change of GitHub's default version can't silently change
# the responses. 2026-03-10's breaking changes don't touch the commits or
# releases list endpoints (checked 2026-10-17), and it will be supported the
# longest.
API_VERSION = "2026-03-10"

# GitHub rejects requests without a User-Agent.
USER_AGENT = "bridgewatch-monitor"

# Page sizes. Most checks return an empty 304, so page size only costs bytes
# when something changed; then GitHub sends the whole first page even if one
# item is new. 30 (GitHub's default) keeps that cost low.
COMMITS_PER_PAGE = 30
# Read at most this many pages looking for the last seen commit
# (10 x 30 = 300 commits) before giving up and reporting a gap.
MAX_COMMIT_PAGES = 10
# Releases are read from one page only. More than 30 releases between two
# checks isn't realistic, and release notes make each entry large.
RELEASES_PER_PAGE = 30

# History (backfill) reads many pages, so it uses GitHub's largest page size
# to keep the number of requests down. Its requests are not part of the
# polling cost being measured, so bigger pages cost nothing that matters.
HISTORY_PER_PAGE = 100
# Safety cap for one stream's history: 100 x 100 = 10,000 items.
MAX_HISTORY_PAGES = 100

# Seconds to wait before each retry of a network error or a 5xx response.
# Two entries = two retries, waiting longer each time.
RETRY_DELAYS = (1.0, 2.0)

# Seconds to wait for GitHub to connect, send, or respond before giving up.
TIMEOUT = 30.0

# A full git commit SHA: 40 lowercase hexadecimal characters.
SHA_PATTERN = re.compile(r"[0-9a-f]{40}")


class GitHubError(RuntimeError):
    """A request to GitHub failed and retrying won't (or didn't) help.

    Attributes:
        status: HTTP status of the failing response, or ``None`` if no
            response arrived (network failure). Goes into ``PollRecord.status``.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class RateLimitExceeded(GitHubError):
    """GitHub refused the request because the rate limit is used up.

    ``check`` stops the whole run when it sees this; the next scheduled run
    continues from the saved state.

    Attributes:
        reset_at: When GitHub will accept requests again, as an ISO 8601 UTC
            string, or ``None`` if GitHub didn't say.
    """

    def __init__(self, message: str, status: int, reset_at: str | None) -> None:
        super().__init__(message, status)
        self.reset_at = reset_at


@dataclass(frozen=True)
class Commit:
    """One commit, reduced to the fields the monitor uses.

    Attributes:
        sha: Full commit SHA.
        title: First line of the commit message.
        committed_at: The *committer* date: when the commit landed on the
            branch, not when it was first written (the author date).
        url: The commit's page on github.com.
    """

    sha: str
    title: str
    committed_at: str
    url: str


@dataclass(frozen=True)
class Release:
    """One published release, reduced to the fields the monitor uses.

    Attributes:
        id: GitHub's numeric release id. Stable even if the tag is renamed,
            so it's what ``StreamState.seen_release_ids`` stores.
        tag: Git tag, e.g. ``v3.33.0``.
        name: Release title; GitHub allows it to be empty, in which case the
            tag is used instead.
        published_at: When the release was published.
        prerelease: Whether the maintainers marked it as a pre-release.
        url: The release's page on github.com.
    """

    id: int
    tag: str
    name: str
    published_at: str
    prerelease: bool
    url: str


@dataclass(frozen=True)
class ListResult:
    """What one ``list_commits`` or ``list_releases`` call found.

    Attributes:
        status: HTTP status of the first page: 200 (new data) or 304 (not
            modified).
        not_modified: ``True`` if GitHub answered 304; ``items`` is then empty.
        etag: Fingerprint of the first page, to save for the next check.
        items: ``Commit`` or ``Release`` objects, newest first. For commits
            with ``until_sha``, only the commits newer than it.
        found_until_sha: Commits only. ``False`` if ``until_sha`` was given
            but never reached (more than ``MAX_COMMIT_PAGES`` pages of new
            commits, or upstream history was rewritten), so some commits may
            be missing. Always ``True`` for releases.
        bytes: Compressed bytes received, summed over all requests.
        requests: Number of HTTP requests made, including retries.
        ratelimit_remaining: Requests left this hour, from the last response.
    """

    status: int
    not_modified: bool
    etag: str | None
    items: tuple[Any, ...]
    found_until_sha: bool
    bytes: int
    requests: int
    ratelimit_remaining: int | None


@dataclass(frozen=True)
class RepoFile:
    """One entry of a repository folder, as it was at a given commit or tag.

    Attributes:
        name: File or folder name, e.g. ``CHANGELOG.md``.
        path: Full path inside the repository, e.g. ``descriptions/api.github.com/CHANGELOG.md``.
        type: ``"file"``, ``"dir"``, ``"symlink"`` or ``"submodule"``.
        sha: Git's *blob hash* of the content. Identical content always has
            the same hash and any change gives a different one, so comparing
            hashes tells whether a file changed without downloading it.
        size: Size in bytes (0 for folders).
    """

    name: str
    path: str
    type: str
    sha: str
    size: int


@dataclass(frozen=True)
class HistoryResult:
    """What one ``history_commits`` or ``history_releases`` call found.

    Attributes:
        items: ``Commit`` or ``Release`` objects, newest first.
        complete: ``False`` if reading stopped at ``MAX_HISTORY_PAGES``
            before reaching the start of history (or the ``since`` date),
            so older items are missing.
        requests: Number of HTTP requests made, including retries.
        bytes: Compressed bytes received, summed over all requests.
    """

    items: tuple[Any, ...]
    complete: bool
    requests: int
    bytes: int


class GitHubClient:
    """A small, synchronous client for the two GitHub endpoints the monitor uses.

    Use it as a context manager so the underlying connection pool is closed::

        with GitHubClient.from_env() as github:
            result = github.list_releases("openai/openai-python")
    """

    def __init__(
        self,
        token: str | None = None,
        *,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Create a client.

        Args:
            token: GitHub token. Without one, requests are anonymous and
                limited to 60 an hour.
            transport: Replaces the real network, for tests
                (``httpx.MockTransport``).
            sleep: Called to wait between retries. Tests pass a function that
                records the delay instead of sleeping.
        """
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": USER_AGENT,
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._http = httpx.Client(base_url=API_URL, headers=headers, timeout=TIMEOUT, transport=transport)
        self._sleep = sleep
        self._download_transport = transport

    @classmethod
    def from_env(cls, **kwargs: Any) -> "GitHubClient":
        """Create a client using the ``GITHUB_TOKEN`` environment variable.

        A missing token is allowed, with a warning: 60 anonymous requests an
        hour is enough for a single run, and it lets teammates try the
        monitor before creating a token.
        """
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        if not token:
            logger.warning("GITHUB_TOKEN is not set; using anonymous requests (limit: 60 per hour)")
        return cls(token or None, **kwargs)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "GitHubClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # -- endpoints ----------------------------------------------------------

    def list_commits(
        self, repository: str, path: str, *, etag: str | None = None, until_sha: str | None = None
    ) -> ListResult:
        """Return the commits touching ``path``, newest first.

        Pagination: page 1 holds the newest commits. If ``until_sha`` is on
        it, stop there. Otherwise more commits landed than fit on one page,
        so read page 2, 3, ... until ``until_sha`` turns up, history runs
        out, or ``MAX_COMMIT_PAGES`` is reached.

        Args:
            repository: ``owner/name``.
            path: File or directory to filter commits by.
            etag: From the previous check. Sent with page 1 only, because
                page 1 alone says whether anything changed.
            until_sha: The newest commit seen last time. Commits from it
                onwards are left out of the result. ``None`` on a first
                check, which reads page 1 only (enough for a baseline).

        Raises:
            RateLimitExceeded: The hourly limit is used up.
            GitHubError: Any other failure, e.g. an unknown repository (404).
        """
        url = f"/repos/{repository}/commits"
        commits: list[Commit] = []
        found = until_sha is None
        tally = _Tally()
        first: httpx.Response | None = None

        for page in range(1, MAX_COMMIT_PAGES + 1):
            params = {"path": path, "per_page": COMMITS_PER_PAGE, "page": page}
            response = self._get(url, params, etag if page == 1 else None, tally)
            if page == 1:
                first = response
                if response.status_code == 304:
                    break

            page_items = _parse_list(response, _parse_commit)
            for commit in page_items:
                if commit.sha == until_sha:
                    found = True
                    break
                commits.append(commit)

            # Stop when the old commit was found, on a first check, or when
            # this was the last page of history (GitHub's Link header has no
            # "next" link).
            if found or "next" not in response.links:
                break

        assert first is not None  # the loop always runs at least once
        return tally.result(first, tuple(commits), found_until_sha=found or first.status_code == 304)

    def list_releases(self, repository: str, *, etag: str | None = None) -> ListResult:
        """Return the newest published releases (one page), newest first.

        Drafts are skipped. They only appear for accounts with push access,
        and a draft hasn't been released. Pre-releases are kept; the caller
        decides what to do with them.

        Raises:
            RateLimitExceeded: The hourly limit is used up.
            GitHubError: Any other failure.
        """
        tally = _Tally()
        response = self._get(f"/repos/{repository}/releases", {"per_page": RELEASES_PER_PAGE}, etag, tally)
        releases: tuple[Release, ...] = ()
        if response.status_code != 304:
            releases = tuple(r for r in _parse_list(response, _parse_release) if r is not None)
        return tally.result(response, releases, found_until_sha=True)

    # -- history (used by backfill) -----------------------------------------

    def history_commits(
        self, repository: str, path: str, *, since: str | None = None, max_pages: int = MAX_HISTORY_PAGES
    ) -> HistoryResult:
        """Return every commit touching ``path``, newest first, back to ``since``.

        Unlike ``list_commits`` there is no ETag and no stopping at a known
        commit: this reads history until it runs out.

        Args:
            repository: ``owner/name``.
            path: File or directory to filter commits by.
            since: ISO 8601 UTC time, e.g. ``2025-01-01T00:00:00Z``; older
                commits are left out. GitHub filters by this itself
                (committer date). ``None`` reads all history.
            max_pages: Safety cap; see ``HistoryResult.complete``.

        Raises:
            RateLimitExceeded, GitHubError: As for ``list_commits``.
        """
        params: dict[str, Any] = {"path": path, "per_page": HISTORY_PER_PAGE}
        if since is not None:
            params["since"] = since
        tally = _Tally()
        commits: list[Commit] = []
        complete = False
        for page in range(1, max_pages + 1):
            response = self._get(f"/repos/{repository}/commits", {**params, "page": page}, None, tally)
            commits.extend(_parse_list(response, _parse_commit))
            if "next" not in response.links:
                complete = True
                break
        return HistoryResult(tuple(commits), complete, tally.requests, tally.bytes)

    def history_releases(
        self, repository: str, *, since: str | None = None, max_pages: int = MAX_HISTORY_PAGES
    ) -> HistoryResult:
        """Return every published release, newest first, back to ``since``.

        The releases endpoint has no date filter, so this reads pages until
        history runs out or a whole page is older than ``since``, and drops
        the older releases itself. Drafts are skipped, as in ``list_releases``.

        Raises:
            RateLimitExceeded, GitHubError: As for ``list_releases``.
        """
        tally = _Tally()
        releases: list[Release] = []
        complete = False
        for page in range(1, max_pages + 1):
            response = self._get(
                f"/repos/{repository}/releases", {"per_page": HISTORY_PER_PAGE, "page": page}, None, tally
            )
            page_releases = [r for r in _parse_list(response, _parse_release) if r is not None]
            # ISO 8601 UTC strings in the same format compare correctly as text.
            in_window = [r for r in page_releases if since is None or r.published_at >= since]
            releases.extend(in_window)
            # GitHub orders releases by creation date, which can differ
            # slightly from the publish date, so stop only once a whole page
            # falls before the cutoff rather than at the first old release.
            whole_page_too_old = since is not None and page_releases and not in_window
            if whole_page_too_old or "next" not in response.links:
                complete = True
                break
        return HistoryResult(tuple(releases), complete, tally.requests, tally.bytes)

    # -- folder contents (used by manifest) ---------------------------------

    def list_directory(self, repository: str, path: str, ref: str) -> tuple[RepoFile, ...]:
        """Return the entries of folder ``path`` as it was at ``ref``.

        ``manifest`` uses this to see which documents changed: each entry's
        blob hash identifies its content, so no file content is downloaded
        (a listing is a few KB even when the files are 13 MB specs). This
        replaced asking GitHub for a commit's changed files, which comes back
        empty when the diff is too large to compute, as it is for big specs.

        Args:
            repository: ``owner/name``.
            path: Folder inside the repository; ``""`` for the top folder.
            ref: Commit SHA, tag or branch name to look at.

        Raises:
            GitHubError: E.g. 404 if the folder didn't exist at ``ref``, or if
                ``path`` is a file rather than a folder. GitHub lists at most
                1,000 entries per folder; ours are far smaller.
            RateLimitExceeded: The hourly limit is used up.
        """
        response = self._get(f"/repos/{repository}/contents/{path}", {"ref": ref}, None, _Tally())
        data = response.json()
        if isinstance(data, dict):
            # GitHub answers a *file* path with one object instead of a list.
            raise GitHubError(f"{repository}/{path} at {ref} is a {data.get('type', 'file')}, not a folder", 200)
        return tuple(_parse_list(response, _parse_repo_file))

    def confirmed_public(self, repository: str) -> bool:
        """Fail closed on redirects, renamed repositories or incomplete metadata."""
        info = self._get(f"/repos/{repository}", {}, None, _Tally()).json()
        return (info.get("private") is False and info.get("visibility") == "public"
                and info.get("full_name", "").casefold() == repository.casefold())

    def request_sbom(self, repository: str) -> str:
        base = f"/repos/{repository}/dependency-graph/sbom"
        response = self._http.get(f"{base}/generate-report")
        if response.status_code != 201:
            raise GitHubError("GitHub SBOM unavailable", response.status_code)
        job = response.json()["sbom_url"].rsplit("/", 1)[-1]
        if not re.fullmatch("[a-fA-F0-9-]{36}", job):
            raise GitHubError("Unexpected SBOM identifier")
        return job

    def fetch_sbom(self, repository: str, job: str) -> dict | None:
        response = self._http.get(f"/repos/{repository}/dependency-graph/sbom/fetch-report/{job}")
        if response.status_code == 202:
            return None
        if response.status_code != 302:
            raise GitHubError("GitHub SBOM fetch failed", response.status_code)
        url = httpx.URL(response.headers["location"])
        if (url.scheme != "https" or url.userinfo or url.port not in (None, 443)
                or not url.host.endswith((".githubusercontent.com", ".blob.core.windows.net", ".amazonaws.com"))):
            raise GitHubError("Unexpected SBOM download destination")
        # The signed URL needs no installation credentials. Never follow a second redirect.
        with httpx.Client(timeout=TIMEOUT, transport=self._download_transport, trust_env=False) as client:
            with client.stream("GET", url) as download:
                if download.status_code != 200:
                    raise GitHubError("SBOM download failed", download.status_code)
                data = bytearray()
                for chunk in download.iter_bytes():
                    if len(data) + len(chunk) > 20 * 1024 * 1024:
                        raise GitHubError("SBOM exceeds size limit")
                    data.extend(chunk)
                return json.loads(data)

    def commit_files(self, repository: str, commit: str) -> list[dict]:
        """Get blob identities, modes and sizes for one immutable revision."""
        tree = self._get(f"/repos/{repository}/git/trees/{commit}", {"recursive": "1"}, None, _Tally()).json()
        if tree.get("truncated"):
            raise GitHubError("Incomplete repository tree", 200)
        return [item for item in tree["tree"] if item["type"] == "blob"]

    def blob(self, repository: str, sha: str) -> bytes:
        """Read a blob by object ID without following symlinks or interpreting paths as URLs."""
        if not SHA_PATTERN.fullmatch(sha):
            raise GitHubError("Invalid blob identity", 200)
        return self._get(f"/repos/{repository}/git/blobs/{sha}", {}, None, _Tally(),
                         accept="application/vnd.github.raw+json").content

    def repository_files(self, repository: str) -> tuple[str, str, tuple[str, ...]]:
        """Return the default branch, its commit and every file path on it.

        ``subscribe`` uses this to find a repository's dependency files with
        two requests, whatever its size: the repository (for its default
        branch) and that branch's whole tree (``?recursive=1``).

        Raises:
            GitHubError: E.g. 404 if the repository doesn't exist or the token
                can't see it (private repositories need a token with access),
                or if GitHub truncated the tree (more than 100,000 entries).
            RateLimitExceeded: The hourly limit is used up.
        """
        branch = self._get(f"/repos/{repository}", {}, None, _Tally()).json()["default_branch"]
        tree = self._get(f"/repos/{repository}/git/trees/{branch}", {"recursive": "1"}, None, _Tally()).json()
        if tree.get("truncated"):
            raise GitHubError(f"{repository}: the file tree is too large for GitHub to list in one response", 200)
        paths = tuple(item["path"] for item in tree.get("tree", []) if item.get("type") == "blob")
        return branch, tree["sha"], paths

    def file_text(self, repository: str, path: str, ref: str) -> str:
        """Return the text of one file at ``ref`` (the raw contents, decoded as UTF-8).

        Raises:
            GitHubError: E.g. 404 if the file didn't exist at ``ref``.
            RateLimitExceeded: The hourly limit is used up.
        """
        response = self._get(
            f"/repos/{repository}/contents/{path}", {"ref": ref}, None, _Tally(), accept="application/vnd.github.raw"
        )
        return response.content.decode("utf-8", errors="replace")

    def resolve_commit_sha(self, repository: str, ref: str) -> str:
        """Return the full commit SHA that ``ref`` (e.g. a release tag) points to.

        ``manifest`` pins release documents to the commit rather than the
        tag, because maintainers can move or delete a tag but a commit's
        content never changes. Asking for GitHub's ``sha`` media type returns
        just the 40-character SHA as plain text, so this is a tiny request.

        Raises:
            GitHubError: E.g. 404 for an unknown ref, or a reply that isn't a SHA.
            RateLimitExceeded: The hourly limit is used up.
        """
        response = self._get(
            f"/repos/{repository}/commits/{ref}", {}, None, _Tally(), accept="application/vnd.github.sha"
        )
        sha = response.text.strip()
        if not SHA_PATTERN.fullmatch(sha):
            raise GitHubError(f"{repository}@{ref}: expected a commit SHA, got {sha[:60]!r}", response.status_code)
        return sha

    # -- one request, with retries ------------------------------------------

    def dispatch(self, repository: str, event_type: str, client_payload: dict[str, Any]) -> None:
        """Send a ``repository_dispatch`` event, which starts workflows in ``repository``.

        Workflows listening for ``repository_dispatch`` with this
        ``event_type`` run on the repository's default branch and can read
        ``client_payload`` as ``github.event.client_payload``. The token must
        have write access to the repository's contents.

        Unlike reads, this is never retried: each accepted request starts a
        workflow run, so retrying after a lost response could start two. The
        caller records successes and tries failures again on its next run.

        Raises:
            RateLimitExceeded: GitHub refused because of rate limits.
            GitHubError: Any other failure, with the status (``None`` for a
                network error) and a hint for the common causes.
        """
        url = f"/repos/{repository}/dispatches"
        try:
            response = self._http.post(url, json={"event_type": event_type, "client_payload": client_payload})
        except httpx.TransportError as error:
            raise GitHubError(f"POST {url}: network error: {error!r}") from None
        if response.status_code == 204:
            return
        _raise_if_rate_limited(response)
        hint = {
            401: " (the token is missing, expired or invalid)",
            403: " (the token cannot write to this repository)",
            404: " (no such repository, or the token has no access to it)",
            422: " (GitHub rejected the payload)",
        }.get(response.status_code, "")
        raise GitHubError(
            f"POST {url} returned {response.status_code}: {_message(response)}{hint}", response.status_code
        )

    def comment(self, repository: str, issue_number: int, body: str) -> None:
        """Post a comment on an issue or pull request (the App's reply to a command).

        Never retried, like ``dispatch``: a lost response could post twice.

        Raises:
            GitHubError: GitHub refused or couldn't be reached.
        """
        url = f"/repos/{repository}/issues/{issue_number}/comments"
        try:
            response = self._http.post(url, json={"body": body})
        except httpx.TransportError as error:
            raise GitHubError(f"POST {url}: network error: {error!r}") from None
        if response.status_code != 201:
            _raise_if_rate_limited(response)
            raise GitHubError(f"POST {url} returned {response.status_code}: {_message(response)}", response.status_code)

    def _get(
        self, url: str, params: dict[str, Any], etag: str | None, tally: "_Tally", *, accept: str | None = None
    ) -> httpx.Response:
        """GET ``url``, retrying network errors and 5xx responses.

        Returns a 200 or 304 response. Every attempt is counted in ``tally``
        (requests and bytes), because failed attempts cost bandwidth too.
        ``accept`` replaces the usual JSON media type for this one request.
        """
        headers = {"If-None-Match": etag} if etag else {}
        if accept is not None:
            headers["Accept"] = accept
        attempts = len(RETRY_DELAYS) + 1

        for attempt in range(1, attempts + 1):
            try:
                response = self._http.get(url, params=params, headers=headers)
            except httpx.TransportError as error:
                # No response at all: connection refused, DNS failure, timeout.
                tally.requests += 1
                problem, status = f"network error: {error!r}", None
            else:
                tally.count(response)
                if response.status_code in (200, 304):
                    return response
                _raise_if_rate_limited(response)
                if response.status_code < 500:
                    # 4xx other than rate limiting (e.g. 404 for a misspelled
                    # repository): asking again would give the same answer.
                    raise GitHubError(
                        f"GET {url} returned {response.status_code}: {_message(response)}",
                        response.status_code,
                    )
                problem, status = f"server error {response.status_code}", response.status_code

            if attempt == attempts:
                raise GitHubError(f"GET {url} failed after {attempts} attempts ({problem})", status)
            delay = RETRY_DELAYS[attempt - 1]
            logger.warning("GET %s: %s; retrying in %.0fs", url, problem, delay)
            self._sleep(delay)

        raise AssertionError("unreachable")  # the loop always returns or raises


# -- helpers -----------------------------------------------------------------


class _Tally:
    """Adds up the cost of every request made by one ``list_*`` call."""

    def __init__(self) -> None:
        self.requests = 0
        self.bytes = 0
        self.ratelimit_remaining: int | None = None

    def count(self, response: httpx.Response) -> None:
        self.requests += 1
        # num_bytes_downloaded is the body as received, before gzip
        # decompression: what actually crossed the network.
        self.bytes += response.num_bytes_downloaded
        remaining = response.headers.get("x-ratelimit-remaining")
        if remaining is not None and remaining.isdigit():
            self.ratelimit_remaining = int(remaining)

    def result(self, first: httpx.Response, items: tuple[Any, ...], found_until_sha: bool) -> ListResult:
        return ListResult(
            status=first.status_code,
            not_modified=first.status_code == 304,
            etag=first.headers.get("etag"),
            items=items,
            found_until_sha=found_until_sha,
            bytes=self.bytes,
            requests=self.requests,
            ratelimit_remaining=self.ratelimit_remaining,
        )


def _raise_if_rate_limited(response: httpx.Response) -> None:
    """Raise ``RateLimitExceeded`` if ``response`` is GitHub refusing over rate limits.

    GitHub signals this with 403 or 429 and either ``x-ratelimit-remaining: 0``
    (the hourly limit) or a ``retry-after`` header (a "secondary" limit for
    bursts). A 403 with neither means "forbidden", which is a different error.
    """
    if response.status_code not in (403, 429):
        return
    headers = response.headers
    reset_at = None
    if "retry-after" in headers and headers["retry-after"].isdigit():
        wait = timedelta(seconds=int(headers["retry-after"]))
        reset_at = _format_utc(datetime.now(UTC) + wait)
    elif headers.get("x-ratelimit-remaining") == "0":
        reset = headers.get("x-ratelimit-reset", "")
        if reset.isdigit():
            reset_at = _format_utc(datetime.fromtimestamp(int(reset), UTC))
    else:
        return
    raise RateLimitExceeded(
        f"GitHub rate limit reached ({response.status_code}); resets at {reset_at or 'an unknown time'}",
        response.status_code,
        reset_at,
    )


def _parse_list(response: httpx.Response, parse_item: Callable[[dict], Any]) -> list[Any]:
    """Decode a JSON list response and convert each item with ``parse_item``.

    GitHub's response shapes are outside our control, so a missing field or
    unexpected type becomes a ``GitHubError`` naming the problem, rather than
    a bare ``KeyError`` deep inside ``check``.
    """
    try:
        data = response.json()
        if not isinstance(data, list):
            raise TypeError(f"expected a JSON list, got {type(data).__name__}")
        return [parse_item(item) for item in data]
    except (ValueError, KeyError, TypeError, AttributeError) as error:
        raise GitHubError(f"Unexpected response from {response.url}: {error!r}", response.status_code) from None


def _parse_commit(item: dict) -> Commit:
    message = item["commit"]["message"] or ""
    return Commit(
        sha=item["sha"],
        # The title is the first line; the rest of the message is the body.
        title=message.splitlines()[0] if message else "",
        committed_at=item["commit"]["committer"]["date"],
        url=item["html_url"],
    )


def _parse_release(item: dict) -> Release | None:
    """Convert one release, or return ``None`` for a draft (not yet released)."""
    if item["draft"]:
        return None
    return Release(
        id=item["id"],
        tag=item["tag_name"],
        name=item["name"] or item["tag_name"],
        published_at=item["published_at"],
        prerelease=item["prerelease"],
        url=item["html_url"],
    )


def _parse_repo_file(item: dict) -> RepoFile:
    return RepoFile(name=item["name"], path=item["path"], type=item["type"], sha=item["sha"], size=item["size"])


def _message(response: httpx.Response) -> str:
    """GitHub's error message from a JSON error body, or the raw text."""
    try:
        data = response.json()
    except ValueError:
        return response.text[:200]
    return data.get("message", "") if isinstance(data, dict) else response.text[:200]


def _format_utc(moment: datetime) -> str:
    """Format like ``models.utc_now``: whole seconds, UTC, trailing ``Z``."""
    return moment.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
