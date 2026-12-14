"""Give older review records the detail the dashboard's review page shows.

Since the repository pages shipped, the worker saves each review's report,
verdict and proposed diff in its record (``outbox/reports/<owner>__<name>.jsonl``),
and the dashboard's review page shows them. Reviews recorded before that have
only a link to their GitHub issue or pull request. Their text is still on
GitHub: the issue or PR body *is* the report, its last "Verdict:" line is the
verdict, and a PR's changed files are the diff.

``backfill_reviews`` reads every record without a ``report``, fetches that
text as the GitHub App (the repositories can be private, so a personal token
won't do), and adds ``report``, ``verdict``, ``commit``, ``kind`` and, for a
PR, ``diff``, plus ``backfilled: true`` so it is clear where they came from.
It runs where the App's private key already is: in the webhook pod
(``kubectl exec deploy/webhook -c webhook -- bridgewatch-monitor
backfill-reviews``), on the mounted state bucket.

Safe to run again: records that have a report are left alone. Each file is
rewritten only if something changed, through a temporary file, so a reader
never sees half a file. Run it between pipeline runs (the hourly job writes
these files too).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from bridgewatch_monitor.github import GitHubError
from bridgewatch_monitor.github_app import GitHubApp

API = "https://api.github.com"
# The same caps as the worker (agent/src/bridgewatch_agent/hosted.py, edits.py).
MAX_REPORT_CHARS = 60_000
MAX_DIFF_CHARS = 20_000
LINK = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/(issues|pull)/(\d+)$")
# "Analyzed: owner/name at cf7c1250745e on 2026-12-14 07:55 UTC"
COMMIT = re.compile(r"\bat ([0-9a-f]{7,40}) on \d{4}-\d{2}-\d{2}")
VERDICTS = {"affected": "affected", "not affected": "not_affected", "blocked": "blocked"}


def parse_verdict(report: str) -> str | None:
    """The last "Verdict: ..." line, as the worker reads it (``bridgewatch_agent.edits``)."""
    verdict = None
    for line in report.splitlines():
        text = line.strip().strip("*_`> ").lower()
        if text.startswith("verdict:"):
            verdict = VERDICTS.get(text.removeprefix("verdict:").strip().strip("*_`. "), verdict)
    return verdict


@dataclass
class BackfillResult:
    filled: int = 0
    skipped: list[str] = field(default_factory=list)  # one line per record that couldn't be filled
    files_changed: list[str] = field(default_factory=list)


def backfill_reviews(
    outbox: Path,
    app: GitHubApp,
    *,
    http: httpx.Client | None = None,
    dry_run: bool = False,
    log: Callable[[str], None] = print,
) -> BackfillResult:
    """Add the report (and a PR's diff) to every review record in ``outbox`` that lacks one.

    Args:
        outbox: The outbox folder: ``reports.jsonl`` and ``reports/*.jsonl``.
        app: Mints one read token per repository (cached by ``GitHubApp``).
        http: Injectable for tests.
        dry_run: Fetch and count, but write nothing.
    """
    client = http or httpx.Client(timeout=30.0)
    result = BackfillResult()
    tokens: dict[str, str | None] = {}

    def token_for(repository: str) -> str | None:
        if repository not in tokens:
            try:
                tokens[repository] = app.installation_token(app.installation_for(repository), repository).token
            except GitHubError as error:
                log(f"  {repository}: no App token ({error})")
                tokens[repository] = None
        return tokens[repository]

    def get(url: str, token: str, **params: Any) -> Any:
        response = client.get(url, params=params, headers={
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"})
        if response.status_code != 200:
            raise GitHubError(f"GitHub answered {response.status_code} for {url}", response.status_code)
        return response.json()

    files = [outbox / "reports.jsonl", *sorted((outbox / "reports").glob("*.jsonl"))]
    for path in files:
        if not path.exists():
            continue
        changed = False
        lines = path.read_text(encoding="utf-8").splitlines()
        for index, line in enumerate(lines):
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue  # left as is: the readers skip it too
            if not isinstance(record, dict) or record.get("report"):
                continue
            match = LINK.match(str(record.get("issue_url") or ""))
            if match is None:
                continue
            repository, what, number = match.group(1), match.group(2), int(match.group(3))
            label = f"{repository}#{number}"
            token = token_for(repository)
            if token is None:
                result.skipped.append(f"{label}: the App is not installed")
                continue
            try:
                issue = get(f"{API}/repos/{repository}/issues/{number}", token)
                body = issue.get("body") or ""
                diff = _pull_request_diff(get, repository, number, token) if what == "pull" else []
            except GitHubError as error:
                result.skipped.append(f"{label}: {error}")
                continue
            commit = COMMIT.search(body)
            record.update({
                "report": body[:MAX_REPORT_CHARS],
                "verdict": parse_verdict(body),
                "kind": record.get("kind") or ("pull_request" if what == "pull" else "issue"),
                "diff": diff,
                "backfilled": True,
            })
            if commit and not record.get("commit"):
                record["commit"] = commit.group(1)
            lines[index] = json.dumps(record)
            changed = True
            result.filled += 1
            log(f"  {label}: report {len(body)} chars, verdict {record['verdict']}, {len(diff)} file(s) in the diff")
        if changed:
            result.files_changed.append(str(path))
            if not dry_run:
                temporary = path.with_suffix(".jsonl.tmp")
                temporary.write_text("\n".join(lines) + "\n", encoding="utf-8")
                temporary.replace(path)
    if http is None:
        client.close()
    return result


def _pull_request_diff(get: Callable[..., Any], repository: str, number: int, token: str) -> list[dict[str, str]]:
    """The PR's changed files as ``{path, patch}``, cut at ``MAX_DIFF_CHARS`` like the worker's."""
    files = get(f"{API}/repos/{repository}/pulls/{number}/files", token, per_page=100)
    diff, used = [], 0
    for item in files:
        patch = item.get("patch") or "(no text diff: file too large or binary)"
        header = f"--- a/{item['filename']}\n+++ b/{item['filename']}\n"
        text = header + patch + ("\n" if not patch.endswith("\n") else "")
        if used + len(text) > MAX_DIFF_CHARS:
            text = text[: max(0, MAX_DIFF_CHARS - used)] + "\n... (cut)\n"
        diff.append({"path": item["filename"], "patch": text})
        used += len(text)
        if used >= MAX_DIFF_CHARS:
            break
    return diff
