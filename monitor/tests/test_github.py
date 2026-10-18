"""Tests for the GitHub client.

No test touches the network. ``httpx.MockTransport`` hands every request to a
Python function that returns a fake response. Two kinds of fake data are used:

- Recorded responses in ``tests/fixtures/github/``: real GitHub replies,
  trimmed, which prove we read the field names GitHub actually sends.
- Small hand-built responses for edge cases that are hard to record on demand
  (pagination, errors, rate limits).
"""

import json
import logging
from pathlib import Path

import httpx
import pytest

from bridgewatch_monitor import github as github_module
from bridgewatch_monitor.github import (
    API_VERSION,
    COMMITS_PER_PAGE,
    HISTORY_PER_PAGE,
    MAX_COMMIT_PAGES,
    Commit,
    GitHubClient,
    GitHubError,
    RateLimitExceeded,
    Release,
)

FIXTURES = Path(__file__).parent / "fixtures" / "github"


def recorded(name):
    """Build an httpx.Response from a recorded fixture file."""
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    if data["body"] is None:
        return httpx.Response(data["status"], headers=data["headers"])
    return httpx.Response(data["status"], headers=data["headers"], json=data["body"])


def streamed(status, body, headers=None):
    """A response whose body arrives as a stream, as it does from the network.

    httpx only counts ``num_bytes_downloaded`` while reading a stream; a
    response built with ``json=`` already holds its body and would report 0.
    """
    content = json.dumps(body).encode("utf-8")
    return httpx.Response(status, headers=headers, stream=httpx.ByteStream(content))


def make_client(handler, token="test-token"):
    """Return a client wired to ``handler`` and the list its retry waits go to."""
    sleeps = []
    client = GitHubClient(token, transport=httpx.MockTransport(handler), sleep=sleeps.append)
    return client, sleeps


def commit_json(sha):
    """A minimal commit in GitHub's list format, with only the fields we read."""
    return {
        "sha": sha,
        "commit": {
            "message": f"Change {sha}\n\nLonger description.",
            "committer": {"date": "2026-10-01T12:00:00Z"},
        },
        "html_url": f"https://github.com/owner/repo/commit/{sha}",
    }


class FakeCommitHistory:
    """Serves a repository's commit history page by page, like GitHub does.

    ``shas`` is the history newest first. Each request is recorded so tests
    can check how many pages were read and which headers were sent.
    """

    def __init__(self, shas):
        self.shas = shas
        self.requests = []
        self.bytes_sent = 0

    def __call__(self, request):
        self.requests.append(request)
        page = int(request.url.params["page"])
        per_page = int(request.url.params["per_page"])
        chunk = self.shas[(page - 1) * per_page : page * per_page]
        headers = {"etag": f'W/"page-{page}"', "x-ratelimit-remaining": str(5000 - len(self.requests))}
        # GitHub's Link header includes rel="next" only when another page exists.
        if page * per_page < len(self.shas):
            headers["link"] = f'<https://api.github.com/next?page={page + 1}>; rel="next"'
        body = [commit_json(sha) for sha in chunk]
        self.bytes_sent += len(json.dumps(body).encode("utf-8"))
        return streamed(200, body, headers)


def shas(count):
    return [f"sha{i:03d}" for i in range(count)]


# -- recorded responses ------------------------------------------------------


def test_parses_recorded_commits_page():
    client, _ = make_client(lambda request: recorded("commits_page.json"))
    result = client.list_commits("stripe/openapi", "latest/openapi.spec3.json")

    assert result.status == 200
    assert not result.not_modified
    assert result.etag == 'W/"43d48f9107b37afff98a5bdb62758b83bc956fecfab417164203a9c08f8b436b"'
    assert result.ratelimit_remaining == 59
    assert len(result.items) == 2
    assert result.items[0] == Commit(
        sha="969d8c308ea65b6dbdef4b6b4a71904027a010b8",
        title="Update OpenAPI for 2026-09-30.endive",
        committed_at="2026-09-30T00:25:06Z",
        url="https://github.com/stripe/openapi/commit/969d8c308ea65b6dbdef4b6b4a71904027a010b8",
    )


def test_parses_recorded_releases_page():
    client, _ = make_client(lambda request: recorded("releases_page.json"))
    result = client.list_releases("openai/openai-python")

    assert result.status == 200
    assert result.found_until_sha
    assert len(result.items) == 2
    assert result.items[0] == Release(
        id=415488315,
        tag="v3.33.0",
        name="v3.33.0",
        published_at="2026-10-17T00:29:04Z",
        prerelease=False,
        url="https://github.com/openai/openai-python/releases/tag/v3.33.0",
    )


def test_not_modified_sends_etag_and_returns_nothing():
    sent = []

    def handler(request):
        sent.append(request)
        return recorded("commits_not_modified.json")

    client, _ = make_client(handler)
    etag = 'W/"43d48f9107b37afff98a5bdb62758b83bc956fecfab417164203a9c08f8b436b"'
    result = client.list_commits("stripe/openapi", "latest/openapi.spec3.json", etag=etag, until_sha="969d8c30")

    assert sent[0].headers["If-None-Match"] == etag
    assert result.status == 304
    assert result.not_modified
    assert result.items == ()
    assert result.etag == etag
    assert result.bytes == 0  # an empty 304 costs no body bytes
    assert result.requests == 1
    assert result.found_until_sha  # nothing changed, so nothing is missing


# -- request details ---------------------------------------------------------


def test_request_headers_and_parameters():
    history = FakeCommitHistory(shas(3))
    client, _ = make_client(history, token="secret")
    client.list_commits("stripe/openapi", "latest/openapi.spec3.json")

    request = history.requests[0]
    assert request.url.path == "/repos/stripe/openapi/commits"
    assert request.url.params["path"] == "latest/openapi.spec3.json"
    assert request.url.params["per_page"] == str(COMMITS_PER_PAGE)
    assert request.url.params["page"] == "1"
    assert request.headers["Authorization"] == "Bearer secret"
    assert request.headers["X-GitHub-Api-Version"] == API_VERSION
    assert request.headers["Accept"] == "application/vnd.github+json"
    assert request.headers["User-Agent"] == "bridgewatch-monitor"
    assert "If-None-Match" not in request.headers  # no etag given


def test_no_token_sends_no_authorization_header():
    history = FakeCommitHistory(shas(1))
    client, _ = make_client(history, token=None)
    client.list_commits("o/r", "p")
    assert "Authorization" not in history.requests[0].headers


def test_from_env_reads_token(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "  from-env  ")
    history = FakeCommitHistory(shas(1))
    client = GitHubClient.from_env(transport=httpx.MockTransport(history))
    client.list_commits("o/r", "p")
    assert history.requests[0].headers["Authorization"] == "Bearer from-env"


def test_from_env_without_token_warns(monkeypatch, caplog):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with caplog.at_level(logging.WARNING):
        GitHubClient.from_env()
    assert "GITHUB_TOKEN is not set" in caplog.text


# -- pagination --------------------------------------------------------------


def test_first_check_reads_one_page_only():
    """With no last-seen commit (baseline), page 1 is all we need."""
    history = FakeCommitHistory(shas(100))
    client, _ = make_client(history)
    result = client.list_commits("o/r", "p")

    assert len(history.requests) == 1
    assert len(result.items) == COMMITS_PER_PAGE
    assert result.found_until_sha


def test_stops_at_last_seen_commit_on_page_one():
    history = FakeCommitHistory(shas(100))
    client, _ = make_client(history)
    result = client.list_commits("o/r", "p", until_sha="sha003")

    assert len(history.requests) == 1
    assert [c.sha for c in result.items] == ["sha000", "sha001", "sha002"]
    assert result.found_until_sha


def test_follows_pages_until_last_seen_commit():
    history = FakeCommitHistory(shas(100))
    client, _ = make_client(history)
    result = client.list_commits("o/r", "p", etag='W/"old"', until_sha="sha040")

    assert len(history.requests) == 2
    assert [c.sha for c in result.items] == [f"sha{i:03d}" for i in range(40)]
    assert result.found_until_sha
    # The etag goes with page 1 only, and the result keeps page 1's etag.
    assert history.requests[0].headers["If-None-Match"] == 'W/"old"'
    assert "If-None-Match" not in history.requests[1].headers
    assert result.etag == 'W/"page-1"'


def test_history_ends_without_last_seen_commit():
    """E.g. upstream history was rewritten: the old commit no longer exists."""
    history = FakeCommitHistory(shas(45))
    client, _ = make_client(history)
    result = client.list_commits("o/r", "p", until_sha="rewritten")

    assert len(history.requests) == 2  # page 2 has no "next" link, so stop
    assert len(result.items) == 45
    assert not result.found_until_sha


def test_gives_up_after_max_pages():
    history = FakeCommitHistory(shas(COMMITS_PER_PAGE * MAX_COMMIT_PAGES + 50))
    client, _ = make_client(history)
    result = client.list_commits("o/r", "p", until_sha="far-back")

    assert len(history.requests) == MAX_COMMIT_PAGES
    assert len(result.items) == COMMITS_PER_PAGE * MAX_COMMIT_PAGES
    assert not result.found_until_sha


def test_bytes_and_requests_add_up_over_pages():
    history = FakeCommitHistory(shas(100))
    client, _ = make_client(history)
    result = client.list_commits("o/r", "p", until_sha="sha070")

    assert result.requests == 3
    assert result.bytes == history.bytes_sent
    assert result.ratelimit_remaining == 4997  # from the last response


# -- releases ----------------------------------------------------------------


def release_json(release_id, tag, name=None, draft=False, prerelease=False):
    return {
        "id": release_id,
        "tag_name": tag,
        "name": name,
        "draft": draft,
        "prerelease": prerelease,
        "published_at": None if draft else "2026-10-10T00:00:00Z",
        "html_url": f"https://github.com/o/r/releases/tag/{tag}",
    }


def test_releases_skip_drafts_and_fall_back_to_tag_for_missing_name():
    body = [
        release_json(3, "v3.0.0-draft", draft=True),
        release_json(2, "v2.1.0rc1", name="", prerelease=True),
        release_json(1, "v2.0.0", name="Version 2"),
    ]
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, json=body)

    client, _ = make_client(handler)
    result = client.list_releases("o/r", etag='W/"x"')

    assert sent[0].url.params["per_page"] == "30"
    assert sent[0].headers["If-None-Match"] == 'W/"x"'
    assert [(r.id, r.name, r.prerelease) for r in result.items] == [
        (2, "v2.1.0rc1", True),
        (1, "Version 2", False),
    ]


def test_releases_not_modified():
    client, _ = make_client(lambda request: httpx.Response(304, headers={"etag": 'W/"x"'}))
    result = client.list_releases("o/r", etag='W/"x"')
    assert result.not_modified
    assert result.items == ()


# -- retries -----------------------------------------------------------------


def flaky(failures, success):
    """Handler that returns/raises each of ``failures`` in turn, then ``success``."""
    calls = []

    def handler(request):
        calls.append(request)
        if len(calls) <= len(failures):
            failure = failures[len(calls) - 1]
            if isinstance(failure, Exception):
                raise failure
            return failure
        return success

    return handler, calls


def test_server_error_is_retried():
    failure = streamed(502, {"message": "Bad Gateway"})
    handler, calls = flaky([failure], streamed(200, [commit_json("a")]))
    client, sleeps = make_client(handler)
    result = client.list_commits("o/r", "p")

    assert len(calls) == 2
    assert sleeps == [1.0]
    # The failed attempt is counted too: it cost a request and bandwidth.
    assert result.requests == 2
    assert result.bytes == len(b'{"message": "Bad Gateway"}') + len(json.dumps([commit_json("a")]).encode())
    assert [c.sha for c in result.items] == ["a"]


def test_network_error_is_retried():
    handler, calls = flaky([httpx.ConnectError("connection refused")], httpx.Response(200, json=[]))
    client, sleeps = make_client(handler)
    result = client.list_releases("o/r")

    assert len(calls) == 2
    assert sleeps == [1.0]
    assert result.items == ()


def test_gives_up_after_two_retries():
    handler, calls = flaky([httpx.Response(503)] * 3, httpx.Response(200, json=[]))
    client, sleeps = make_client(handler)

    with pytest.raises(GitHubError, match="failed after 3 attempts") as caught:
        client.list_releases("o/r")
    assert caught.value.status == 503
    assert len(calls) == 3
    assert sleeps == [1.0, 2.0]  # waits longer each time


def test_persistent_network_error_has_no_status():
    handler, _ = flaky([httpx.ReadTimeout("timed out")] * 3, httpx.Response(200, json=[]))
    client, _ = make_client(handler)

    with pytest.raises(GitHubError, match="network error") as caught:
        client.list_releases("o/r")
    assert caught.value.status is None


def test_not_found_is_not_retried():
    handler, calls = flaky([httpx.Response(404, json={"message": "Not Found"})], httpx.Response(200, json=[]))
    client, sleeps = make_client(handler)

    with pytest.raises(GitHubError, match="404: Not Found") as caught:
        client.list_commits("o/misspelled", "p")
    assert caught.value.status == 404
    assert len(calls) == 1
    assert sleeps == []


# -- rate limits -------------------------------------------------------------


def test_hourly_rate_limit_raises_with_reset_time():
    exhausted = httpx.Response(
        403,
        headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1792255241"},
        json={"message": "API rate limit exceeded"},
    )
    handler, calls = flaky([exhausted], httpx.Response(200, json=[]))
    client, sleeps = make_client(handler)

    with pytest.raises(RateLimitExceeded) as caught:
        client.list_releases("o/r")
    assert caught.value.status == 403
    assert caught.value.reset_at == "2026-10-17T16:40:41Z"
    assert len(calls) == 1  # never retried: the next run picks up instead
    assert sleeps == []


def test_secondary_rate_limit_with_retry_after():
    handler, _ = flaky([httpx.Response(429, headers={"retry-after": "60"})], httpx.Response(200, json=[]))
    client, _ = make_client(handler)

    with pytest.raises(RateLimitExceeded) as caught:
        client.list_releases("o/r")
    assert caught.value.status == 429
    assert caught.value.reset_at is not None


def test_forbidden_without_rate_limit_headers_is_a_plain_error():
    handler, _ = flaky(
        [httpx.Response(403, headers={"x-ratelimit-remaining": "4000"}, json={"message": "Forbidden"})],
        httpx.Response(200, json=[]),
    )
    client, _ = make_client(handler)

    with pytest.raises(GitHubError) as caught:
        client.list_releases("o/r")
    assert not isinstance(caught.value, RateLimitExceeded)
    assert caught.value.status == 403


# -- unexpected responses ----------------------------------------------------


def test_response_that_is_not_a_list_is_an_error():
    client, _ = make_client(lambda request: httpx.Response(200, json={"message": "surprise"}))
    with pytest.raises(GitHubError, match="expected a JSON list"):
        client.list_releases("o/r")


def test_item_missing_a_field_is_an_error():
    broken = commit_json("a")
    del broken["commit"]["committer"]
    client, _ = make_client(lambda request: httpx.Response(200, json=[broken]))
    with pytest.raises(GitHubError, match="committer"):
        client.list_commits("o/r", "p")


def test_retry_delays_match_the_documented_policy():
    """Two retries, waiting longer each time (decided in the step 3 design)."""
    assert github_module.RETRY_DELAYS == (1.0, 2.0)


# -- history (backfill) ------------------------------------------------------


def test_history_commits_reads_every_page_with_since():
    history = FakeCommitHistory(shas(250))
    client, _ = make_client(history)
    result = client.history_commits("o/r", "p", since="2025-01-01T00:00:00Z")

    assert [request.url.params["page"] for request in history.requests] == ["1", "2", "3"]
    first = history.requests[0]
    assert first.url.params["per_page"] == str(HISTORY_PER_PAGE)
    assert first.url.params["since"] == "2025-01-01T00:00:00Z"  # GitHub filters by date
    assert "If-None-Match" not in first.headers  # no ETags for history
    assert len(result.items) == 250
    assert result.complete
    assert result.requests == 3
    assert result.bytes == history.bytes_sent


def test_history_commits_without_since_reads_all_history():
    history = FakeCommitHistory(shas(5))
    client, _ = make_client(history)
    result = client.history_commits("o/r", "p")

    assert "since" not in history.requests[0].url.params
    assert [commit.sha for commit in result.items] == shas(5)


def test_history_commits_stops_at_page_cap():
    history = FakeCommitHistory(shas(500))
    client, _ = make_client(history)
    result = client.history_commits("o/r", "p", max_pages=2)

    assert len(history.requests) == 2
    assert len(result.items) == 2 * HISTORY_PER_PAGE
    assert not result.complete  # older commits exist but weren't read


class FakeReleaseHistory:
    """Serves releases page by page; ``releases`` is a list of (id, published_at), newest first."""

    def __init__(self, releases, per_page=2):
        self.releases = releases
        self.per_page = per_page  # small pages keep the tests short
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        page = int(request.url.params["page"])
        chunk = self.releases[(page - 1) * self.per_page : page * self.per_page]
        body = [
            {**release_json(release_id, f"v{release_id}"), "published_at": published}
            for release_id, published in chunk
        ]
        headers = {}
        if page * self.per_page < len(self.releases):
            headers["link"] = f'<https://api.github.com/next?page={page + 1}>; rel="next"'
        return streamed(200, body, headers)


RELEASE_HISTORY = [
    (6, "2026-06-01T00:00:00Z"),
    (5, "2026-03-01T00:00:00Z"),
    (4, "2025-12-01T00:00:00Z"),
    (3, "2025-06-01T00:00:00Z"),
    (2, "2025-01-01T00:00:00Z"),
    (1, "2024-06-01T00:00:00Z"),
]


def test_history_releases_without_since_reads_everything():
    fake = FakeReleaseHistory(RELEASE_HISTORY)
    client, _ = make_client(fake)
    result = client.history_releases("o/r")

    assert [release.id for release in result.items] == [6, 5, 4, 3, 2, 1]
    assert len(fake.requests) == 3
    assert fake.requests[0].url.params["per_page"] == str(HISTORY_PER_PAGE)
    assert result.complete


def test_history_releases_keeps_reading_past_a_partly_old_page():
    """Pages are [6, 5] [4, 3] [2, 1]. With since 2025-09-01, page 2 holds one
    release inside the window (4) and one before it (3). Release order can
    differ slightly from publish order, so a mixed page doesn't stop reading;
    only the old releases are dropped."""
    fake = FakeReleaseHistory(RELEASE_HISTORY)
    client, _ = make_client(fake)
    result = client.history_releases("o/r", since="2025-09-01T00:00:00Z")

    assert [release.id for release in result.items] == [6, 5, 4]
    assert len(fake.requests) == 3  # page 3 read, found entirely too old
    assert result.complete


def test_history_releases_stops_early_when_older_pages_remain():
    long_history = RELEASE_HISTORY + [(0, "2024-01-01T00:00:00Z"), (-1, "2023-06-01T00:00:00Z")]
    fake = FakeReleaseHistory(long_history)
    client, _ = make_client(fake)
    result = client.history_releases("o/r", since="2025-09-01T00:00:00Z")

    assert len(fake.requests) == 3  # page 4 exists but is never requested
    assert [release.id for release in result.items] == [6, 5, 4]


def test_history_errors_are_raised():
    handler, _ = flaky([streamed(404, {"message": "Not Found"})], streamed(200, []))
    client, _ = make_client(handler)
    with pytest.raises(GitHubError, match="404"):
        client.history_commits("o/missing", "p")


# -- folder listings (manifest) ----------------------------------------------


def test_parses_recorded_directory_listing():
    sent = []

    def handler(request):
        sent.append(request)
        return recorded("directory_listing.json")

    client, _ = make_client(handler)
    ref = "8eb34aece21c55830f8029c5da69b3058ae7d8b7"
    files = client.list_directory("github/rest-api-description", "descriptions/api.github.com", ref)

    assert sent[0].url.path == "/repos/github/rest-api-description/contents/descriptions/api.github.com"
    assert sent[0].url.params["ref"] == ref
    by_name = {entry.name: entry for entry in files}
    assert len(files) == 8
    spec = by_name["api.github.com.json"]
    assert spec.path == "descriptions/api.github.com/api.github.com.json"
    assert spec.type == "file"
    assert spec.sha.startswith("aa5103f01e")  # the hash seen when designing this
    assert spec.size > 10_000_000  # a 13 MB spec, listed without downloading it
    assert by_name["CHANGELOG.md"].sha.startswith("8ab4479a0e")
    assert by_name["dereferenced"].type == "dir"


def test_lists_a_repositorys_top_folder_at_a_tag():
    sent = []

    def handler(request):
        sent.append(request)
        return recorded("directory_listing_root_at_tag.json")

    client, _ = make_client(handler)
    files = client.list_directory("twilio/twilio-oai", "", "2.10.0")

    assert sent[0].url.path == "/repos/twilio/twilio-oai/contents/"
    assert sent[0].url.params["ref"] == "2.10.0"
    names = {entry.name for entry in files}
    assert {"CHANGES.md", "UPGRADE.md", "spec"} <= names


def test_listing_a_file_instead_of_a_folder_is_an_error():
    a_file = {"name": "CHANGES.md", "path": "CHANGES.md", "type": "file", "sha": "abc", "size": 10, "content": "..."}
    client, _ = make_client(lambda request: streamed(200, a_file))
    with pytest.raises(GitHubError, match="is a file, not a folder"):
        client.list_directory("twilio/twilio-oai", "CHANGES.md", "2.10.0")


def test_missing_folder_at_ref_is_a_404_error():
    """E.g. Stripe's latest/ folder didn't exist before January 2026."""
    client, sleeps = make_client(lambda request: streamed(404, {"message": "Not Found"}))
    with pytest.raises(GitHubError) as caught:
        client.list_directory("stripe/openapi", "latest", "0123abc")
    assert caught.value.status == 404
    assert sleeps == []  # not retried


def test_listing_entry_missing_a_field_is_an_error():
    broken = [{"name": "x", "path": "x", "type": "file", "size": 1}]  # no sha
    client, _ = make_client(lambda request: streamed(200, broken))
    with pytest.raises(GitHubError, match="sha"):
        client.list_directory("o/r", "", "main")


# -- tag -> commit (manifest) ------------------------------------------------

SHA = "d9775142962ea67d5f3d50c5021a23ae6d330c5b"


def test_resolve_commit_sha_asks_for_the_plain_sha():
    sent = []

    def handler(request):
        sent.append(request)
        return httpx.Response(200, text=SHA + "\n")

    client, _ = make_client(handler)
    assert client.resolve_commit_sha("twilio/twilio-oai", "2.10.0") == SHA
    assert sent[0].url.path == "/repos/twilio/twilio-oai/commits/2.10.0"
    assert sent[0].headers["Accept"] == "application/vnd.github.sha"  # just the SHA, not the full commit


def test_other_requests_keep_the_json_media_type():
    history = FakeCommitHistory(shas(1))
    client, _ = make_client(history)
    client.list_commits("o/r", "p")
    assert history.requests[0].headers["Accept"] == "application/vnd.github+json"


def test_resolve_commit_sha_rejects_a_reply_that_is_not_a_sha():
    client, _ = make_client(lambda request: httpx.Response(200, text='{"sha": "..."}'))
    with pytest.raises(GitHubError, match="expected a commit SHA"):
        client.resolve_commit_sha("o/r", "v1.0.0")


def test_resolve_commit_sha_unknown_ref_is_an_error():
    client, _ = make_client(lambda request: streamed(422, {"message": "No commit found for SHA: nope"}))
    with pytest.raises(GitHubError) as caught:
        client.resolve_commit_sha("o/r", "nope")
    assert caught.value.status == 422
