"""Receive the BridgeWatch GitHub App's webhooks (``bridgewatch-monitor webhook``).

GitHub sends an HTTP POST to the App's webhook URL whenever something the
App cares about happens: it was installed or uninstalled, repositories were
added to or removed from an installation, someone pushed, a repository was
renamed. Locally that URL is a smee.io channel, and the smee client forwards
each delivery to this server; in the cloud the server will have a public
HTTPS address of its own. The code is the same either way.

What happens to one delivery (``POST /webhook``):

1. **Verify the signature.** GitHub signs the raw request body with the
   webhook secret (HMAC-SHA256) and sends the result in
   ``X-Hub-Signature-256``. Anyone on the internet can POST to the URL, so a
   delivery whose signature doesn't match is refused with 401 before
   anything else is read. The check runs over the *raw bytes*: parsing and
   re-serializing the JSON could change spacing and break the match.
2. **Skip repeats.** Each delivery has a unique ``X-GitHub-Delivery`` id. A
   delivery already handled by this process is acknowledged and ignored.
   Handlers are idempotent anyway (subscribing twice is an update, removing
   something absent does nothing), so this only saves work.
3. **Answer at once** with 202 Accepted. GitHub waits at most 10 seconds,
   and reading the dependency files of several repositories can take longer.
4. **Do the work afterwards** (FastAPI background task, in a worker thread),
   by routing on the event name and the payload's ``action``. See ``route``.

A failed event is logged and forgotten by the repeat check, so pressing
"Redeliver" on the App's Advanced settings page retries it.
``bridgewatch-monitor app-sync`` repairs anything that was missed entirely.
"""

import hashlib
import hmac
import json
import logging
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from bridgewatch_monitor.github_app import GitHubApp
from bridgewatch_monitor.installations import remove_installation, remove_repositories, sync_repository
from bridgewatch_monitor.models import Source
from bridgewatch_monitor.subscribe import is_dependency_file, rename, unsubscribe

logger = logging.getLogger(__name__)

SECRET_VARIABLE = "BRIDGEWATCH_APP_WEBHOOK_SECRET"

# How many delivery ids to remember for the repeat check. GitHub redelivers
# within minutes, so a short memory is enough; it keeps memory use bounded.
REMEMBERED_DELIVERIES = 1000

# A push payload lists at most this many commits; a longer push may have
# changed dependency files in commits we can't see, so it is checked anyway.
PUSH_COMMIT_LIMIT = 2048


def verify_signature(secret: str, body: bytes, header: str | None) -> bool:
    """Return whether ``header`` is GitHub's signature of ``body`` with ``secret``.

    ``hmac.compare_digest`` takes the same time however many characters
    match. A plain ``==`` stops at the first difference, and an attacker who
    can time many attempts could learn a valid signature one character at a
    time (a "timing attack").
    """
    if not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


@dataclass(frozen=True)
class Context:
    """What the event handlers need: the App (for tokens), the sources and the subscriber file."""

    app: GitHubApp
    sources: list[Source]
    subscribers: Path


def route(event: str, payload: dict[str, Any], context: Context) -> list[str]:
    """Handle one webhook event; return one line per subscription change (or why there was none).

    ===================================  ==========================================
    Event / action                       Effect
    ===================================  ==========================================
    installation created, unsuspend      discover and subscribe each repository
    installation deleted                 unsubscribe everything it covered
    installation_repositories added      discover and subscribe those repositories
    installation_repositories removed    unsubscribe them
    push                                 rediscover if the default branch's
                                         dependency files changed
    repository renamed, transferred      move the entry to the new name
    repository deleted, archived         unsubscribe
    repository unarchived                discover and subscribe again
    anything else                        nothing (ping, suspend, permissions...)
    ===================================  ==========================================

    Raises:
        GitHubError: GitHub couldn't be reached or refused (logged by the caller).
        SubscriberError: The change would make ``subscribers.json`` invalid.
    """
    action = payload.get("action")
    installation_id = (payload.get("installation") or {}).get("id")
    app, sources, path = context.app, context.sources, context.subscribers

    if event == "installation" and action in ("created", "unsuspend"):
        # "created" lists the chosen repositories; "unsuspend" doesn't, so ask.
        listed = payload.get("repositories")
        repositories = (
            [r["full_name"] for r in listed] if listed is not None else app.installation_repositories(installation_id)
        )
        return [sync_repository(app, installation_id, name, sources, path) for name in repositories]
    if event == "installation" and action == "deleted":
        return remove_installation(installation_id, sources, path) or ["installation removed; nothing was subscribed"]
    if event == "installation_repositories" and action == "added":
        return [sync_repository(app, installation_id, r["full_name"], sources, path)
                for r in payload["repositories_added"]]
    if event == "installation_repositories" and action == "removed":
        names = [r["full_name"] for r in payload["repositories_removed"]]
        return remove_repositories(names, sources, path) or ["repositories removed; none was subscribed"]
    if event == "push":
        return _push(payload, installation_id, context)
    if event == "repository":
        return _repository(payload, action, installation_id, context)
    return [f"{event}{'.' + action if action else ''}: nothing to do"]


def _push(payload: dict[str, Any], installation_id: int, context: Context) -> list[str]:
    """Re-read the dependencies only when a push could have changed them.

    Ignored: pushes to other branches (they don't count until merged), branch
    deletions, and pushes whose commits touch no dependency file, which is
    nearly all of them. No model runs here: the agent runs only when an
    upstream package changes. A push just keeps the recorded pins current, so
    that ``notify`` sends the right releases.
    """
    repository = payload["repository"]
    name = repository["full_name"]
    if payload.get("deleted") or payload.get("ref") != f"refs/heads/{repository['default_branch']}":
        return [f"{name}: push to {payload.get('ref')}; not the default branch"]
    commits = payload.get("commits") or []
    touched = sorted({
        path for commit in commits for key in ("added", "modified", "removed") for path in commit.get(key, [])
        if is_dependency_file(path)
    })
    if not touched and len(commits) < PUSH_COMMIT_LIMIT:
        return [f"{name}: push changed no dependency file"]
    reason = ", ".join(touched) if touched else f"{len(commits)}+ commits, not all listed"
    return [f"{name}: push changed {reason}",
            sync_repository(context.app, installation_id, name, context.sources, context.subscribers)]


def _repository(payload: dict[str, Any], action: str, installation_id: int, context: Context) -> list[str]:
    """Follow a repository that was renamed, moved, archived or deleted."""
    name = payload["repository"]["full_name"]
    sources, path = context.sources, context.subscribers
    if action in ("renamed", "transferred"):
        changes = payload.get("changes") or {}
        owner, repo = name.split("/", 1)
        if action == "renamed":
            repo = changes["repository"]["name"]["from"]
        else:
            previous = changes["owner"]["from"]
            owner = (previous.get("user") or previous.get("organization"))["login"]
        old = f"{owner}/{repo}"
        if rename(old, name, sources, path=path):
            return [f"{old}: now {name}; subscription moved"]
        return [f"{old}: now {name}; was not subscribed"]
    if action in ("deleted", "archived"):
        removed = unsubscribe(name, sources, path=path)
        return [f"{name}: {action}; " + ("unsubscribed" if removed else "was not subscribed")]
    if action == "unarchived":
        return [sync_repository(context.app, installation_id, name, sources, path)]
    return [f"repository.{action}: nothing to do"]


def create_app(secret: str, handle: Callable[[str, dict[str, Any]], list[str]]) -> FastAPI:
    """Build the web server. ``handle(event, payload)`` does the work; tests pass a fake one.

    Args:
        secret: The webhook secret entered on the App's settings page.
        handle: Called in a background thread after GitHub has its answer.
    """
    if not secret:
        raise ValueError(f"{SECRET_VARIABLE} is empty")
    api = FastAPI(title="BridgeWatch GitHub App webhook", docs_url=None, redoc_url=None, openapi_url=None)
    seen: OrderedDict[str, None] = OrderedDict()

    def process(event: str, delivery: str, payload: dict[str, Any]) -> None:
        try:
            for line in handle(event, payload):
                logger.info("[%s] %s", delivery[:8], line)
        except Exception:
            # Forget the delivery so GitHub's "Redeliver" button retries it.
            seen.pop(delivery, None)
            logger.exception("[%s] %s event failed; redeliver it from the App's settings, or run app-sync",
                             delivery[:8], event)

    @api.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @api.post("/webhook")
    async def receive(request: Request, background: BackgroundTasks) -> JSONResponse:
        body = await request.body()
        if not verify_signature(secret, body, request.headers.get("X-Hub-Signature-256")):
            logger.warning("refused a delivery with a missing or wrong signature")
            raise HTTPException(status_code=401, detail="invalid signature")
        event = request.headers.get("X-GitHub-Event")
        delivery = request.headers.get("X-GitHub-Delivery", "")
        if not event:
            raise HTTPException(status_code=400, detail="missing X-GitHub-Event")
        try:
            payload = json.loads(body)
        except ValueError:
            raise HTTPException(status_code=400, detail="body is not JSON") from None
        if delivery and delivery in seen:
            return JSONResponse({"status": "duplicate"}, status_code=200)
        if delivery:
            seen[delivery] = None
            while len(seen) > REMEMBERED_DELIVERIES:
                seen.popitem(last=False)
        logger.info("[%s] received %s%s", delivery[:8], event, f".{payload['action']}" if "action" in payload else "")
        background.add_task(process, event, delivery, payload)
        return JSONResponse({"status": "accepted"}, status_code=202)

    return api
