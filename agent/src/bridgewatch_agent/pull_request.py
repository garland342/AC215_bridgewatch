"""Turn a review's accepted edits into a branch and a pull request, through GitHub's API.

The worker never runs ``git push``. It builds the commit with GitHub's Git
Data API instead, from the files' new contents (``edits.ProposedChanges``):

1. Read the analyzed commit's tree (``GET /git/commits/{sha}``).
2. Create a new tree: that tree with the changed files replaced
   (``POST /git/trees``, contents inline).
3. Create a commit with that tree on top of the analyzed commit
   (``POST /git/commits``). No author is given, so GitHub records the App's
   bot (``bridgewatch-ac-215[bot]``) and marks the commit Verified.
4. Point the branch at it (``PATCH /git/refs/heads/{branch}``, forced, or
   ``POST /git/refs`` the first time).
5. Open the pull request against the default branch, or update the open one
   for that branch (``/pulls``).

Why not ``git push`` from the clone: no git identity or push credentials in
the worker, the clone can be deleted as soon as the agent is done, and the
commit is signed by GitHub.

Needs the App's **Contents: write** (trees, commits, branches) and **Pull
requests: write** permissions, which it was registered with.

One branch per package (``bridgewatch/openai``, or ``bridgewatch/upgrades``
for a repository's review of everything it is behind on), as Dependabot does:
when openai 3.69.0 arrives while the 3.68.0 PR is still open, the review
force-updates the same branch and edits that PR (title included) instead of
opening a second one. Bridgewatch never merges.

Ordinary upgrade PRs require edits that change code (``hosted._pull_request_changes``);
security drafts may include validated pin-only changes on a new branch.
"""

from __future__ import annotations

import re
import sys
from typing import Protocol

from bridgewatch_agent.edits import ProposedChanges

BRANCH_PREFIX = "bridgewatch/"
ONBOARDING_BRANCH = f"{BRANCH_PREFIX}upgrades"

# The command that refreshes each lock file after the dependency file changed.
LOCK_REFRESH = {
    "uv.lock": "uv lock",
    "poetry.lock": "poetry lock",
    "Pipfile.lock": "pipenv lock",
    "package-lock.json": "npm install --package-lock-only",
    "yarn.lock": "yarn install",
    "pnpm-lock.yaml": "pnpm install --lockfile-only",
}


class GitHubClient(Protocol):
    """What this module needs from ``hosted.GitHubIssues``: one authenticated API call."""

    def request(self, method: str, url: str, json_body: dict | None = None, params: dict | None = None,
                *, missing_ok: bool = False): ...

    def find_issue(self, repository: str, marker: str) -> dict | None: ...


def branch_name(label: str) -> str:
    """``bridgewatch/<label>`` made safe for a git branch name.

    Anything other than letters, digits, ``.``, ``_`` and ``-`` becomes ``-``
    (git refuses spaces, ``~``, ``^``, ``:``, ``..`` and more).
    """
    safe = re.sub(r"[^A-Za-z0-9._-]+", "-", label)
    safe = re.sub(r"\.{2,}", ".", safe).strip(".-")
    if safe.endswith(".lock"):  # reserved by git
        safe = safe[: -len(".lock")]
    return BRANCH_PREFIX + (safe or "change")


def changes_section(changes: ProposedChanges) -> list[str]:
    """The pull request's lines about the change itself: files, caveats, what to do before merging."""
    files = ", ".join(f"`{path}`" for path in changes.files)
    count = len(changes.edits)
    lines = [f"**Proposed changes:** {count} edit{'s' if count != 1 else ''} in {files}"]
    if not changes.changes_dependency_file:
        lines.append("**Note:** no dependency file was changed, so the version pin is unchanged;"
                     " update it as part of this upgrade if needed.")
    # A lock file only goes stale when a dependency file changed.
    stale = changes.lock_files if changes.changes_dependency_file else []
    if stale:
        refresh = "; ".join(
            f"`{path}`: run `{LOCK_REFRESH.get(path.rsplit('/', 1)[-1], 'your package manager')}`" for path in stale
        )
        lines.append(f"**Lock files were not updated.** Refresh them on this branch before merging ({refresh}).")
    lines.append("_Bridgewatch did not run your code or tests: review the diff and let your CI run before"
                 " merging. Bridgewatch never merges; a later review of this package updates this branch,"
                 " replacing commits pushed to it._")
    return lines


def publish(github: GitHubClient, repository: str, base_commit: str, branch: str, changes: ProposedChanges,
            title: str, body: str, *, draft: bool = False) -> tuple[str, bool]:
    """Commit ``changes`` on top of ``base_commit`` as ``branch`` and open or update its PR.

    Returns:
        The pull request's URL, and whether it was just opened.

    Raises:
        hosted.WorkerError: GitHub refused or could not be reached (retryable).
        ValueError: ``changes`` has no files.
    """
    if not changes.files:
        raise ValueError("no changes to publish")
    api = f"/repos/{repository}"
    default_branch = github.request("GET", api)["default_branch"]
    if draft:
        head = github.request("GET", f"{api}/git/ref/heads/{default_branch}")["object"]["sha"]
        if head != base_commit:
            raise ValueError("Default branch changed during validation")
    base_tree = github.request("GET", f"{api}/git/commits/{base_commit}")["tree"]["sha"]
    tree = github.request("POST", f"{api}/git/trees", {
        "base_tree": base_tree,
        "tree": [{"path": path, "mode": changes.modes.get(path, "100644"), "type": "blob", "content": content}
                 for path, content in changes.files.items()],
    })["sha"]
    message = f"{title}\n\nProposed by Bridgewatch's hosted analysis:\n" + "\n".join(
        f"- {path}" for path in changes.files
    )
    commit = github.request("POST", f"{api}/git/commits",
                            {"message": message, "tree": tree, "parents": [base_commit]})["sha"]

    if github.request("GET", f"{api}/git/ref/heads/{branch}", missing_ok=True) is None:
        github.request("POST", f"{api}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit})
    elif draft:
        raise ValueError("Security branch already exists")
    else:
        # Forced: the branch is Bridgewatch's; a re-review replaces its commit.
        github.request("PATCH", f"{api}/git/refs/heads/{branch}", {"sha": commit, "force": True})

    owner = repository.split("/", 1)[0]
    open_prs = github.request("GET", f"{api}/pulls", params={"head": f"{owner}:{branch}", "state": "open"})
    if open_prs and draft:
        raise ValueError("Security branch already has a PR")
    if open_prs:
        number = open_prs[0]["number"]
        updated = github.request("PATCH", f"{api}/pulls/{number}", {"title": title, "body": body})
        return updated["html_url"], False
    created = github.request("POST", f"{api}/pulls",
                             {"title": title, "head": branch, "base": default_branch, "body": body, **({"draft": True} if draft else {})})
    return created["html_url"], True


def close_superseded_issue(github: GitHubClient, repository: str, marker: str, pull_request_url: str) -> None:
    """Close the open issue an earlier review posted for the same change, pointing to the PR.

    Best effort: the PR is already open, so a failure here is only logged
    (retrying would repeat the whole review for a cosmetic step).
    """
    from bridgewatch_agent.hosted import WorkerError  # hosted imports this module

    try:
        issue = github.find_issue(repository, marker)
        if issue is None or issue.get("state") != "open":
            return
        number = issue["number"]
        github.request("POST", f"/repos/{repository}/issues/{number}/comments",
                       {"body": f"Bridgewatch: superseded by {pull_request_url}, which proposes the changes."})
        github.request("PATCH", f"/repos/{repository}/issues/{number}",
                       {"state": "closed", "state_reason": "completed"})
    except WorkerError as error:
        print(f"warning: could not close the earlier issue for {repository}: {error}", file=sys.stderr)
