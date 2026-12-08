"""BridgeWatch's hosted analysis worker: ``bridgewatch-agent-analyze``.

Hosted analysis means BridgeWatch, not the subscribing repository, runs the
agent: our model, our search over the real documentation index, no API key
or workflow for the repository to set up. For each change event delivered to
a repository with ``"delivery": "hosted"`` (``monitor/data/subscribers.json``),
the worker:

1. shallow-clones the repository's default branch into a temporary folder;
2. runs the agent (``handle_event``'s trigger rules, task message and
   ``run_agent``) with that clone as its workspace;
3. reports the verdict on the repository as a GitHub issue, updating the
   issue it opened earlier for the same event rather than opening another;
4. deletes the clone.

Messages arrive through the monitor's outbox (``monitor/data/outbox/``), one
JSON file per (event, repository): ``{"repository": "owner/name",
"envelope": {...}}``. A handled file moves to ``outbox/done/``; a file that
can never be handled (malformed, or a refused event) moves to
``outbox/failed/``; anything that may work next time (network, model,
GitHub) stays where it is, so the next run retries it. Each issue posted is
recorded in ``outbox/reports.jsonl`` for the dashboard. ``--no-issue``
previews: it prints each report and leaves the messages queued. In the cloud
the folder becomes a queue carrying the same message.

Code handling rules: the clone is read, never executed, and deleted after the
run; only the verdict and its citations are kept, in the issue. The token
(``BRIDGEWATCH_REPO_TOKEN``: read access to code, write access to issues; a
GitHub App's per-repository token later) reaches git through environment
variables, never the command line or the clone's ``.git/config``.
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
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from bridgewatch_agent.events import ChangeEnvelope, build_task_message, load_envelope
from bridgewatch_agent.handle_event import run_agent, should_handle

TOKEN_VARIABLE = "BRIDGEWATCH_REPO_TOKEN"
# GitHub names: the owner starts with a letter or digit (letters, digits, '-');
# the repository may use '.', but is never '.' or '..' (a path segment).
REPOSITORY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/(?!\.\.?$)[A-Za-z0-9_.-]+$")
GITHUB_API = "https://api.github.com"
# GitHub rejects issue bodies over 65,536 characters; leave room for the frame.
MAX_REPORT_CHARS = 60_000
# How many pages of the repository's issues to search for an earlier report.
MAX_ISSUE_PAGES = 10

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2

Runner = Callable[[str, Path], Awaitable[tuple[str, Counter[str]]]]


class WorkerError(RuntimeError):
    """A failure that may not recur (network, git, GitHub, model): retry later."""


@dataclass(frozen=True)
class Analysis:
    """The agent's verdict on one repository for one change."""

    repository: str
    commit: str
    report: str
    tool_calls: Counter[str] = field(default_factory=Counter)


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
    task = build_task_message(envelope)
    with tempfile.TemporaryDirectory(prefix="bridgewatch-") as temporary:
        workspace = Path(temporary) / "repository"
        commit = cloner(repository, token, workspace)
        try:
            report, tool_calls = asyncio.run(runner(task, workspace))
        except Exception as error:  # Vertex AI, network, credentials
            raise WorkerError(f"agent run failed: {type(error).__name__}: {error}") from error
    if not report.strip():
        raise WorkerError("the agent returned an empty report")
    return Analysis(repository, commit, report, tool_calls), ""


# -- reporting ----------------------------------------------------------------


def issue_title(envelope: ChangeEnvelope) -> str:
    return f"BridgeWatch: {envelope.event.integration} {envelope.event.version_label}"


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
        "",
        "---",
        f"_Generated by BridgeWatch's hosted analysis. Tools used: {tools}. "
        "The repository was read, not executed, and the copy was deleted after the run._",
    ])


class GitHubIssues:
    """Create or update BridgeWatch's report issue on a repository."""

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
        existing = self._find(repository, marker)
        if existing is not None:
            response = self._request("PATCH", f"/repos/{repository}/issues/{existing}", {"title": title, "body": body})
            return response["html_url"], False
        response = self._request("POST", f"/repos/{repository}/issues", {"title": title, "body": body})
        return response["html_url"], True

    def _find(self, repository: str, marker: str) -> int | None:
        for page in range(1, MAX_ISSUE_PAGES + 1):
            items = self._request(
                "GET", f"/repos/{repository}/issues", params={"state": "all", "per_page": 100, "page": page}
            )
            for item in items:
                # The issues endpoint also lists pull requests; skip them.
                if "pull_request" not in item and marker in (item.get("body") or ""):
                    return item["number"]
            if len(items) < 100:
                return None
        return None

    def _request(self, method: str, url: str, json_body: dict | None = None, params: dict | None = None) -> Any:
        try:
            response = self._http.request(method, url, json=json_body, params=params)
        except httpx.TransportError as error:
            raise WorkerError(f"{method} {url}: network error: {error!r}") from None
        if response.status_code >= 400:
            hint = {401: " (invalid token)", 403: " (the token cannot use issues here)",
                    404: " (no such repository, or no access)", 410: " (issues are disabled)"}
            raise WorkerError(f"{method} {url} returned {response.status_code}{hint.get(response.status_code, '')}")
        return response.json()


# -- outbox -------------------------------------------------------------------


@dataclass
class OutboxResult:
    path: Path
    outcome: str  # "reported", "printed", "skipped", "invalid", "retry"
    detail: str = ""


def process_outbox(
    outbox: Path,
    token: str,
    issues: GitHubIssues | None,
    *,
    runner: Runner = run_agent,
    cloner: Callable[[str, str, Path], str] = clone_repository,
    out=sys.stdout,
) -> list[OutboxResult]:
    """Handle every message in ``outbox``, oldest first.

    Args:
        issues: Where to report; ``None`` prints each report instead.
    """
    results = []
    for path in sorted(outbox.glob("*.json"), key=lambda candidate: candidate.stat().st_mtime):
        try:
            message = json.loads(path.read_text(encoding="utf-8"))
            repository = message["repository"]
            envelope = load_envelope(json.dumps(message["envelope"]))
            analysis, reason = analyze_repository(envelope, repository, token, runner=runner, cloner=cloner)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as error:
            # EnvelopeError is a ValueError: malformed or refused, so never retried.
            _move(path, outbox / "failed")
            results.append(OutboxResult(path, "invalid", str(error)))
            continue
        except WorkerError as error:
            results.append(OutboxResult(path, "retry", str(error)))
            continue

        if analysis is None:
            _move(path, outbox / "done")
            results.append(OutboxResult(path, "skipped", reason))
            continue
        if issues is None:
            # A preview: the message stays in the outbox for the run that reports.
            print(issue_body(envelope, analysis), file=out)
            results.append(OutboxResult(path, "printed", "left in the outbox"))
            continue
        try:
            url, created = issues.report(repository, issue_title(envelope), issue_body(envelope, analysis),
                                         issue_marker(envelope))
        except WorkerError as error:
            results.append(OutboxResult(path, "retry", str(error)))
            continue
        _move(path, outbox / "done")
        _record_report(outbox, envelope, repository, url, created)
        results.append(OutboxResult(path, "reported", f"{'opened' if created else 'updated'} {url}"))
    return results


def _record_report(outbox: Path, envelope: ChangeEnvelope, repository: str, url: str, created: bool) -> None:
    """Append one line to ``outbox/reports.jsonl``: which issue reports which change.

    The dashboard's Subscriptions panel reads this (through the RAG API) to
    link each subscribed repository to its latest reports.
    """
    record = {
        "repository": repository,
        "event_id": envelope.event.event_id,
        "change": f"{envelope.event.integration} {envelope.event.version_label}",
        "issue_url": url,
        "opened": created,
        "reported_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    with (outbox / "reports.jsonl").open("a", encoding="utf-8") as file:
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
            "on it, and report the verdict as a GitHub issue. Reads the monitor's outbox."
        ),
    )
    parser.add_argument("--outbox", type=Path, required=True, metavar="DIR",
                        help="the monitor's outbox folder, e.g. monitor/data/outbox")
    parser.add_argument("--no-issue", action="store_true",
                        help="preview: print each report instead of opening an issue, and leave the messages queued")
    args = parser.parse_args(argv)

    token = os.environ.get(TOKEN_VARIABLE, "").strip()
    if not token:
        print(f"error: set {TOKEN_VARIABLE} to a token that can read the repositories' code "
              "and write their issues", file=sys.stderr)
        return EXIT_CONFIG
    if not args.outbox.is_dir():
        print(f"nothing to do: {args.outbox} does not exist", file=sys.stderr)
        return EXIT_OK

    issues = None if args.no_issue else GitHubIssues(token)
    try:
        results = process_outbox(args.outbox, token, issues)
    finally:
        if issues is not None:
            issues.close()
    for result in results:
        print(f"{result.path.name[:24]}…  {result.outcome}  {result.detail}", file=sys.stderr)
    if not results:
        print("nothing to do: the outbox is empty", file=sys.stderr)
    return EXIT_FAILED if any(result.outcome == "retry" for result in results) else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
