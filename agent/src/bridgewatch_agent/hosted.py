"""BridgeWatch's hosted analysis worker: ``bridgewatch-agent-analyze``.

Hosted analysis means BridgeWatch, not the subscribing repository, runs the
agent: our model, our search over the real documentation index, no API key
or workflow for the repository to set up. For each change event delivered to
a repository with ``"delivery": "hosted"`` (``monitor/data/subscribers.json``),
the worker:

1. shallow-clones the repository's default branch into a temporary folder;
2. runs the agent (``handle_event``'s trigger rules, task message and
   ``run_agent``) with that clone as its workspace. The agent can propose
   exact edits with ``propose_edit`` (``edits.py``): the version pin and
   the code an upgrade needs; each is checked against the clone as it is
   proposed, and nothing is written to the clone;
3. reports the verdict on the repository. With edits, as a pull request
   (``pull_request.py``): the edits committed on ``bridgewatch/<package>``
   through GitHub's API, the report as its body, and the issue an earlier
   review opened for the same change closed in favor of it. Only edits that
   change code count: a version bump alone is reported as an issue, as is a
   review the agent couldn't decide (``blocked``) or one without a safe fix.
   A review that finds the repository not affected posts nothing; it is only
   recorded for the dashboard. A later review of
   the same package updates the open PR, and a later review of the same
   change updates its issue, instead of posting again;
4. deletes the clone.

Messages arrive through the monitor's outbox (``monitor/data/outbox/``), one
JSON file per (event, repository): ``{"repository": "owner/name",
"envelope": {...}}``. A handled file moves to ``outbox/done/``; a file that
can never be handled (malformed, or a refused event) moves to
``outbox/failed/``; anything that may work next time (network, model,
GitHub) stays where it is, so the next run retries it. A message for a
repository the BridgeWatch GitHub App isn't installed on also stays, as
"waiting": it is handled once the owner installs the App. Each issue posted
is recorded in ``outbox/reports/<owner>__<name>.jsonl`` for the dashboard. ``--no-issue``
previews: it prints each report and leaves the messages queued.
``--repository`` and ``--limit`` handle a subset, e.g. one message while
testing. In the cloud the folder becomes a queue carrying the same message.

Access: everything is done as the GitHub App (``github_app.py``). For each
message the worker mints a token that covers only that message's repository
and expires after an hour, just before cloning, and uses it for the clone
and the issue, so issues come from ``bridgewatch-ac-215[bot]``. No personal
token is used. The token reaches git through environment variables, never
the command line or the clone's ``.git/config``.

Code handling rules: the clone is read, never executed, and deleted after the
run; only the verdict, its citations and the proposed edits are kept, in the
issue or pull request. Bridgewatch never merges.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from bridgewatch_agent import pull_request
from bridgewatch_agent.edits import ProposedChanges, create_edit_tools, parse_verdict
from bridgewatch_agent.events import ChangeEnvelope, build_task_message, load_envelope
from bridgewatch_agent.github_app import AppConfigError, AppNotInstalled, AppTokenError, GitHubAppTokens
from bridgewatch_agent.handle_event import run_agent, should_handle
from bridgewatch_agent.onboarding import (
    BehindPackage,
    build_onboarding_task,
    create_onboarding_tools,
    identity,
    load_onboarding,
    onboarding_change,
    onboarding_key,
    onboarding_title,
)
from bridgewatch_agent.tools import create_changelog_tools, create_package_registry_tools, create_sdk_diff_tools

# GitHub names: the owner starts with a letter or digit (letters, digits, '-');
# the repository may use '.', but is never '.' or '..' (a path segment).
REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/(?!\.\.?$)[A-Za-z0-9_.-]+$")
GITHUB_API = "https://api.github.com"
# GitHub rejects issue bodies over 65,536 characters; leave room for the frame.
MAX_REPORT_CHARS = 60_000
# Folder in the outbox with one review-record file per repository (see report_file).
REPORTS_FOLDER = "reports"
# How many pages of the repository's issues to search for an earlier report.
MAX_ISSUE_PAGES = 10
# An onboarding message this new is being reviewed by its own Job (started by
# the webhook when the repository connected); the hourly run leaves it alone,
# and only picks it up if that Job never ran.
ONBOARDING_GRACE_SECONDS = 1_800
# Outcomes in which the agent ran (or was about to report), for --limit.
AGENT_OUTCOMES = {"reported", "recorded", "printed", "retry"}

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2

# (task, workspace, extra tools) -> (report, tool-call counts)
Runner = Callable[[str, Path, Sequence[Callable[..., Any]]], Awaitable[tuple[str, Counter[str]]]]
# Returns a token for one repository; raises AppNotInstalled or AppTokenError.
TokenSource = Callable[[str], str]


class WorkerError(RuntimeError):
    """A failure that may not recur (network, git, GitHub, model): retry later."""


@dataclass(frozen=True)
class Analysis:
    """The agent's verdict on one repository for one change."""

    repository: str
    commit: str
    report: str
    tool_calls: Counter[str] = field(default_factory=Counter)
    # The edits the agent proposed (None when it proposed none): a pull request.
    changes: ProposedChanges | None = None


# -- clone --------------------------------------------------------------------


def clone_repository(
    repository: str, token: str, destination: Path, *, run: Callable[..., Any] = subprocess.run
) -> str:
    """Shallow-clone ``repository``'s default branch into ``destination``; return its commit.

    The token is sent as an HTTP header that git reads from ``GIT_CONFIG_*``
    environment variables, so it never appears in the process list, the
    command, error messages or the clone's ``.git/config``.

    Raises:
        ValueError: ``repository`` is not ``owner/name``.
        WorkerError: git failed (no access, network, missing repository).
    """
    if not REPOSITORY_PATTERN.match(repository):
        raise ValueError(f"not a GitHub repository name: {repository!r}")
    credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    env = {
        **os.environ,
        "GIT_TERMINAL_PROMPT": "0",  # fail instead of asking for a password
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {credentials}",
    }
    url = f"https://github.com/{repository}.git"
    cloned = run(
        ["git", "clone", "--depth", "1", "--no-tags", "--quiet", url, str(destination)],
        env=env, capture_output=True, text=True,
    )
    if cloned.returncode != 0:
        raise WorkerError(f"git clone {repository} failed: {cloned.stderr.strip() or cloned.returncode}")
    head = run(["git", "-C", str(destination), "rev-parse", "HEAD"], capture_output=True, text=True)
    if head.returncode != 0:
        raise WorkerError(f"could not read the cloned commit of {repository}")
    return head.stdout.strip()


# -- analysis -----------------------------------------------------------------


def upstream_tools(envelope: ChangeEnvelope) -> tuple[Callable[..., Any], ...]:
    """Tools bound to the change's upstream repository, for this one analysis.

    An SDK release gets ``read_changelog``: every release note between the
    repository's pinned version and the release, breaking changes first (read
    from the file, so none depend on a search query); ``compare_sdk_versions``: the SDK's code diff between
    the repository's pinned version and the release, which shows exactly what
    the changelog only summarizes; and ``check_package_versions``: what PyPI or
    npm says about both versions (runtime, dependencies, yanked/deprecated). Commits (API specs) have no versions to
    compare, so they get none. ``GITHUB_TOKEN``, if set, raises GitHub's rate
    limit for these public reads; it needs no access to anyone's repositories.
    """
    event = envelope.event
    if event.stream != "releases" or event.source_kind != "sdk_source":
        return ()
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    return (
        *create_changelog_tools(event.repository, event.ref, token=token),
        *create_sdk_diff_tools(event.repository, event.ref, token=token),
        *create_package_registry_tools(),
    )


def analyze_repository(
    envelope: ChangeEnvelope,
    repository: str,
    token: str,
    *,
    runner: Runner = run_agent,
    cloner: Callable[[str, str, Path], str] = clone_repository,
) -> tuple[Analysis | None, str]:
    """Clone ``repository``, run the agent on it for ``envelope``'s change, delete the clone.

    Returns:
        ``(analysis, "")``, or ``(None, reason)`` when the trigger rules skip
        the event (e.g. a prerelease).

    Raises:
        EnvelopeError: The event must never start work (backfilled history).
        WorkerError: Cloning or the agent run failed; worth retrying.
    """
    handle, reason = should_handle(envelope)
    if not handle:
        return None, reason
    task = build_task_message(envelope, can_propose_edits=True)
    with tempfile.TemporaryDirectory(prefix="bridgewatch-") as temporary:
        workspace = Path(temporary) / "repository"
        commit = cloner(repository, token, workspace)
        # Bound to this clone: edits are checked against it while it exists.
        propose_edit, changes = create_edit_tools(workspace)
        try:
            report, tool_calls = asyncio.run(runner(task, workspace, (*upstream_tools(envelope), propose_edit)))
        except Exception as error:  # Vertex AI, network, credentials
            raise WorkerError(f"agent run failed: {type(error).__name__}: {error}") from error
    if not report.strip():
        raise WorkerError("the agent returned an empty report")
    return Analysis(repository, commit, report, tool_calls, _pull_request_changes(changes)), ""


def analyze_onboarding(
    repository: str,
    packages: list[BehindPackage],
    token: str,
    *,
    runner: Runner = run_agent,
    cloner: Callable[[str, str, Path], str] = clone_repository,
) -> Analysis:
    """Clone ``repository`` and run one review of every package it is behind on (see ``onboarding.py``).

    Raises:
        WorkerError: Cloning or the agent run failed; worth retrying.
    """
    task = build_onboarding_task(repository, packages, can_propose_edits=True)
    tools = create_onboarding_tools(packages, token=os.environ.get("GITHUB_TOKEN", "").strip())
    with tempfile.TemporaryDirectory(prefix="bridgewatch-") as temporary:
        workspace = Path(temporary) / "repository"
        commit = cloner(repository, token, workspace)
        propose_edit, changes = create_edit_tools(workspace)
        try:
            report, tool_calls = asyncio.run(runner(task, workspace, (*tools, propose_edit)))
        except Exception as error:  # Vertex AI, network, credentials
            raise WorkerError(f"agent run failed: {type(error).__name__}: {error}") from error
    if not report.strip():
        raise WorkerError("the agent returned an empty report")
    return Analysis(repository, commit, report, tool_calls, _pull_request_changes(changes))


def _pull_request_changes(changes: ProposedChanges) -> ProposedChanges | None:
    """The edits worth a pull request, or None to report in an issue.

    Only edits that change code: a version bump on its own (the agent is told
    not to propose one, and this enforces it) would duplicate Dependabot and
    pile up a PR per release, so the review is reported as an issue instead.
    """
    return changes if changes.edits and changes.changes_code else None


# -- reporting ----------------------------------------------------------------


@dataclass(frozen=True)
class Report:
    """What to post for one handled message, and how to record it in the repository's report file."""

    title: str
    body: str
    marker: str  # hidden line that finds the same issue on a later run
    event_id: str
    change: str
    branch: str  # the pull request's branch, used when the analysis proposed edits
    # Which packages the review covered, for the dashboard's per-package status:
    # {"integration", "to"} plus "ecosystem", "package" and "from" when known.
    upgrades: tuple[dict[str, str], ...] = ()


def event_report(envelope: ChangeEnvelope, analysis: Analysis) -> Report:
    event = envelope.event
    # A release names a version ("v3.68.0" -> "3.68.0"); a spec commit doesn't.
    upgrades = ({"integration": event.integration, "to": event.ref.removeprefix("v")},) \
        if event.stream == "releases" else ()
    return Report(issue_title(envelope), issue_body(envelope, analysis), issue_marker(envelope),
                  event.event_id, f"{event.integration} {event.version_label}",
                  # One branch per package: a newer release updates the open PR instead of adding one.
                  pull_request.branch_name(event.integration), upgrades)


def onboarding_report(
    packages: list[BehindPackage], analysis: Analysis, *, key: str | None = None, now: datetime | None = None
) -> Report:
    """The issue for a review of several upgrades: laid out like a release's issue, one per repository.

    A later review of the same repository updates this issue (same hidden
    marker) instead of opening another.

    With ``key`` (a package a push just added), the review has the package's
    own marker and event id (``onboarding.identity``) and its edits go on the
    package's branch (``bridgewatch/stripe``), the branch the package's later
    releases update too, never on the full review's ``bridgewatch/upgrades``.
    """
    marker, event_id = identity(key)
    branch = pull_request.ONBOARDING_BRANCH if key is None else pull_request.branch_name(key)
    when = (now or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M UTC")
    report = analysis.report
    if len(report) > MAX_REPORT_CHARS:
        report = report[:MAX_REPORT_CHARS] + "\n\n_(report truncated)_"
    tools = ", ".join(f"{name} ×{count}" for name, count in sorted(analysis.tool_calls.items())) or "none"
    upgrades = "\n".join(
        f"- {p.integration} ({p.upstream}): {p.version} → "
        f"[{p.latest}](https://github.com/{p.upstream}/releases)"
        for p in packages
    )
    body = "\n".join([
        marker,
        "**Upstream changes:**",
        upgrades,
        f"**Analyzed:** `{analysis.repository}` at `{analysis.commit[:12]}` on {when}",
        "",
        report,
        *_changes_lines(analysis),
        "",
        "---",
        f"_Generated by Bridgewatch's hosted analysis. Tools used: {tools}. "
        "The repository was read, not executed, and the copy was deleted after the run._",
    ])
    upgrades = tuple(
        {"integration": p.integration, "ecosystem": p.ecosystem, "package": p.package, "from": p.version, "to": p.latest}
        for p in packages
    )
    return Report(onboarding_title(packages), body, marker, event_id, onboarding_change(packages), branch, upgrades)


def _changes_lines(analysis: Analysis) -> list[str]:
    """The pull request's section about the proposed edits; nothing for an issue."""
    return ["", *pull_request.changes_section(analysis.changes)] if analysis.changes else []



def issue_title(envelope: ChangeEnvelope) -> str:
    return f"Bridgewatch: {envelope.event.integration} {envelope.event.version_label}"


def issue_marker(envelope: ChangeEnvelope) -> str:
    """A hidden line identifying the event, so a later run finds and updates the same issue."""
    return f"<!-- bridgewatch-event: {envelope.event.event_id} -->"


def issue_body(envelope: ChangeEnvelope, analysis: Analysis, *, now: datetime | None = None) -> str:
    event = envelope.event
    report = analysis.report
    if len(report) > MAX_REPORT_CHARS:
        report = report[:MAX_REPORT_CHARS] + "\n\n_(report truncated)_"
    tools = ", ".join(f"{name} ×{count}" for name, count in sorted(analysis.tool_calls.items())) or "none"
    when = (now or datetime.now(UTC)).strftime("%Y-%m-%d %H:%M UTC")
    return "\n".join([
        issue_marker(envelope),
        f"**Upstream change:** {event.integration} ({event.repository}), [{event.version_label}]({event.url}), "
        f"published {event.occurred_at}",
        f"**Analyzed:** `{analysis.repository}` at `{analysis.commit[:12]}` on {when}",
        "",
        report,
        *_changes_lines(analysis),
        "",
        "---",
        f"_Generated by Bridgewatch's hosted analysis. Tools used: {tools}. "
        "The repository was read, not executed, and the copy was deleted after the run._",
    ])


class GitHubIssues:
    """BridgeWatch's GitHub client for one repository token: report issues, and the
    API calls ``pull_request.py`` uses to commit edits and open pull requests."""

    def __init__(self, token: str, *, transport: httpx.BaseTransport | None = None) -> None:
        self._http = httpx.Client(
            base_url=GITHUB_API,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "bridgewatch-agent",
            },
            timeout=30,
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def report(self, repository: str, title: str, body: str, marker: str) -> tuple[str, bool]:
        """Update the issue carrying ``marker``, or open one; return its URL and whether it is new.

        Raises:
            WorkerError: GitHub refused or could not be reached.
        """
        existing = self.find_issue(repository, marker)
        if existing is not None:
            number = existing["number"]
            response = self.request("PATCH", f"/repos/{repository}/issues/{number}", {"title": title, "body": body})
            return response["html_url"], False
        response = self.request("POST", f"/repos/{repository}/issues", {"title": title, "body": body})
        return response["html_url"], True

    def find_issue(self, repository: str, marker: str) -> dict | None:
        """The issue (open or closed) whose body carries ``marker``, or None."""
        for page in range(1, MAX_ISSUE_PAGES + 1):
            items = self.request(
                "GET", f"/repos/{repository}/issues", params={"state": "all", "per_page": 100, "page": page}
            )
            for item in items:
                # The issues endpoint also lists pull requests; skip them.
                if "pull_request" not in item and marker in (item.get("body") or ""):
                    return item
            if len(items) < 100:
                return None
        return None

    def request(self, method: str, url: str, json_body: dict | None = None, params: dict | None = None,
                *, missing_ok: bool = False) -> Any:
        """One API call; returns the JSON body, or None for a 404 when ``missing_ok``.

        Raises:
            WorkerError: GitHub refused or could not be reached.
        """
        try:
            response = self._http.request(method, url, json=json_body, params=params)
        except httpx.TransportError as error:
            raise WorkerError(f"{method} {url}: network error: {error!r}") from None
        if missing_ok and response.status_code == 404:
            return None
        if response.status_code >= 400:
            hint = {401: " (invalid or expired token)", 403: " (the App lacks permission for this here)",
                    404: " (no such repository, or the App can't see it)", 410: " (issues are disabled)",
                    422: " (GitHub refused the change)"}
            raise WorkerError(f"{method} {url} returned {response.status_code}{hint.get(response.status_code, '')}")
        return response.json()


# -- outbox -------------------------------------------------------------------


@dataclass
class OutboxResult:
    path: Path
    outcome: str  # "reported", "recorded" (not affected, nothing posted), "printed", "skipped", "invalid", "retry", "waiting"
    detail: str = ""


def process_outbox(
    outbox: Path,
    tokens: TokenSource,
    *,
    report: bool = True,
    issues_for: Callable[[str], GitHubIssues] = GitHubIssues,
    runner: Runner = run_agent,
    cloner: Callable[[str, str, Path], str] = clone_repository,
    out=sys.stdout,
    repository: str | None = None,
    limit: int | None = None,
    onboarding_only: bool = False,
    now: Callable[[], float] = time.time,
) -> list[OutboxResult]:
    """Handle the messages in ``outbox``, oldest first.

    For each message: read it, apply the trigger rules, mint a token for its
    repository, clone and analyze, then report with the same token.

    Args:
        tokens: Mints a token for one repository (``GitHubAppTokens`` in
            production; tests pass a stub).
        report: ``False`` prints each report instead of opening an issue
            and leaves the message queued (``--no-issue``).
        issues_for: Builds the issue client from a token; tests pass a fake.
        repository: Only handle messages for this ``owner/name``.
        limit: Run the agent for at most this many messages (after the
            filter); messages waiting for the App, skipped or invalid don't count.
        onboarding_only: Only handle onboarding messages (``--onboarding``,
            the Job the webhook starts when a repository connects). Without
            it, onboarding messages younger than ``ONBOARDING_GRACE_SECONDS``
            are skipped: their own Job is handling them.
    """
    results: list[OutboxResult] = []
    if report and not onboarding_only and os.getenv("BRIDGEWATCH_SECURITY_DRAFTS") == "1":
        from bridgewatch_agent.security_reviews import process
        try:
            results.extend(process(outbox, tokens, issues_for, cloner, now, repository, limit))
        except OSError:
            print("Security outbox unavailable", file=sys.stderr)
    for path in sorted(outbox.glob("*.json"), key=lambda candidate: candidate.stat().st_mtime):
        # The limit caps agent runs (their cost), so only messages that
        # reached the agent count: a message waiting for the App, skipped or
        # invalid must not use up the hour's allowance, or a few of them at
        # the front of the queue would block everything behind them forever.
        if limit is not None and sum(r.outcome in AGENT_OUTCOMES for r in results) >= limit:
            break
        is_onboarding = path.name.startswith("onboarding.")
        if onboarding_only and not is_onboarding:
            continue
        if is_onboarding and not onboarding_only and now() - path.stat().st_mtime < ONBOARDING_GRACE_SECONDS:
            continue
        changes: ProposedChanges | None = None
        try:
            message = json.loads(path.read_text(encoding="utf-8"))
            target = message["repository"]
            if repository is not None and target.lower() != repository.lower():
                continue
            if "onboarding" in message:
                # A newly connected repository: one review of everything it is behind on.
                packages = load_onboarding(message)
                key = onboarding_key(message)  # a package a push just added, or None
                token = tokens(target)
                analysis = analyze_onboarding(target, packages, token, runner=runner, cloner=cloner)
                prepared = onboarding_report(packages, analysis, key=key)
                changes = analysis.changes
            else:
                envelope = load_envelope(json.dumps(message["envelope"]))
                # Trigger rules first: a skipped event (e.g. a prerelease) needs no token.
                handle, reason = should_handle(envelope)
                if not handle:
                    _move(path, outbox / "done")
                    results.append(OutboxResult(path, "skipped", reason))
                    continue
                token = tokens(target)
                analysis, reason = analyze_repository(envelope, target, token, runner=runner, cloner=cloner)
                prepared = event_report(envelope, analysis) if analysis is not None else None
                changes = analysis.changes if analysis is not None else None
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            # EnvelopeError is a ValueError: malformed or refused, so never retried.
            _move(path, outbox / "failed")
            results.append(OutboxResult(path, "invalid", str(error)))
            continue
        except AppNotInstalled as error:
            results.append(OutboxResult(path, "waiting", str(error)))
            continue
        except (WorkerError, AppTokenError) as error:
            results.append(OutboxResult(path, "retry", str(error)))
            continue

        if prepared is None:
            _move(path, outbox / "done")
            results.append(OutboxResult(path, "skipped", reason))
            continue
        if not report:
            # A preview: the message stays in the outbox for the run that reports.
            print(prepared.body, file=out)
            results.append(OutboxResult(path, "printed", "left in the outbox"))
            continue
        github = issues_for(token)
        try:
            if changes is not None:
                # Edits: commit them on the change's branch and open (or update) its PR.
                url, created = pull_request.publish(github, target, analysis.commit, prepared.branch, changes,
                                                    prepared.title, prepared.body)
                pull_request.close_superseded_issue(github, target, prepared.marker, url)
                kind = "pull_request"
            elif analysis is not None and parse_verdict(analysis.report) == "not_affected":
                # Nothing to change: no issue. An issue saying "nothing to do"
                # for every release of a fast-moving package is noise to a
                # maintainer; the review is recorded and shown on the
                # repository's Bridgewatch page instead. "blocked" (the agent
                # could not decide) and reports without a verdict still open
                # an issue, so a person looks.
                url, created, kind = None, False, "none"
            else:
                url, created = github.report(target, prepared.title, prepared.body, prepared.marker)
                kind = "issue"
        except WorkerError as error:
            results.append(OutboxResult(path, "retry", str(error)))
            continue
        finally:
            github.close()
        _move(path, outbox / "done")
        _record_report(outbox, prepared, target, url, created, kind, analysis)
        if kind == "none":
            results.append(OutboxResult(path, "recorded", "not affected: nothing posted on GitHub"))
            continue
        what = "pull request" if kind == "pull_request" else "issue"
        results.append(OutboxResult(path, "reported", f"{'opened' if created else 'updated'} {what} {url}"))
    return results


def report_file(outbox: Path, repository: str) -> Path:
    """``outbox/reports/<owner>__<name>.jsonl``: the review records of one repository.

    One file per repository, not one shared file: on the state bucket (GCS
    FUSE) an append rewrites the whole object, so two reviews finishing at
    once could overwrite each other's line in a shared file. Only one review
    per repository runs at a time (the review cooldown), so a file has one
    writer. The older shared ``outbox/reports.jsonl`` is still read by the API.
    """
    return outbox / REPORTS_FOLDER / f"{repository.replace('/', '__')}.jsonl"


def _record_report(outbox: Path, prepared: Report, repository: str, url: str | None, created: bool,
                   kind: str = "issue", analysis: Analysis | None = None) -> None:
    """Append one line to the repository's report file: what was reviewed, the outcome, and why.

    The dashboard (through the API) lists these as the repository's review
    history and shows one as a review's detail page. ``issue_url`` keeps its
    name for the readers that already validate it; ``kind`` says whether it
    is an ``issue``, a ``pull_request`` or ``none`` (not affected: nothing
    posted, ``issue_url`` is null). The detail fields:

    - ``verdict``: ``affected``, ``not_affected`` or ``blocked``, from the
      report's last "Verdict:" line (``None`` if the agent left it out);
    - ``upgrades``: the packages covered (see ``Report.upgrades``);
    - ``report``: the agent's markdown report (cut at ``MAX_REPORT_CHARS``);
    - ``diff``: the proposed change per file, only when a PR was opened;
    - ``commit`` and ``tool_calls``: what was reviewed and how.
    """
    record: dict[str, Any] = {
        "repository": repository,
        "event_id": prepared.event_id,
        "change": prepared.change,
        "issue_url": url,
        "kind": kind,
        "opened": created,
        "reported_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "upgrades": list(prepared.upgrades),
    }
    if analysis is not None:
        record.update({
            "verdict": parse_verdict(analysis.report),
            "report": analysis.report[:MAX_REPORT_CHARS],
            "commit": analysis.commit,
            "tool_calls": dict(analysis.tool_calls),
            "diff": analysis.changes.diffs() if analysis.changes else [],
        })
    path = report_file(outbox, repository)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        file.write(json.dumps(record) + "\n")


def _move(path: Path, folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    os.replace(path, folder / path.name)


# -- command ------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bridgewatch-agent-analyze",
        description=(
            "BridgeWatch's hosted analysis: clone each repository a change was delivered to, run the agent "
            "on it, and report the verdict: a pull request when it proposes edits, otherwise a GitHub issue. "
            "Reads the monitor's outbox."
        ),
    )
    parser.add_argument("--outbox", type=Path, required=True, metavar="DIR",
                        help="the monitor's outbox folder, e.g. monitor/data/outbox")
    parser.add_argument("--no-issue", action="store_true",
                        help="preview: print each report instead of opening an issue or pull request, "
                             "and leave the messages queued")
    parser.add_argument("--repository", metavar="OWNER/NAME",
                        help="only handle messages for this repository")
    parser.add_argument("--limit", type=int, metavar="N",
                        help="handle at most N messages (e.g. 1 while testing)")
    parser.add_argument("--onboarding", action="store_true",
                        help="only handle onboarding reviews of newly connected repositories")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")

    try:
        tokens = GitHubAppTokens.from_env()
    except AppConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG
    if not args.outbox.is_dir():
        print(f"nothing to do: {args.outbox} does not exist", file=sys.stderr)
        return EXIT_OK

    try:
        results = process_outbox(args.outbox, tokens, report=not args.no_issue,
                                 repository=args.repository, limit=args.limit, onboarding_only=args.onboarding)
    finally:
        tokens.close()
    for result in results:
        print(f"{result.path.name[:24]}…  {result.outcome}  {result.detail}", file=sys.stderr)
    if not results:
        print("nothing to do: no matching messages in the outbox", file=sys.stderr)
    # "waiting" is not a failure: those messages are handled once the App is installed.
    return EXIT_FAILED if any(result.outcome == "retry" for result in results) else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
