"""Command-line entry point: ``bridgewatch-monitor <command>``.

This is a thin layer with no monitoring logic. It reads the options, builds
the pieces (registry, store, GitHub client), calls the command's function,
prints a short report and returns an exit code. Commands: ``check``,
``backfill``, ``manifest``, ``envelope``, ``subscribe``, ``notify``,
``app-status``, ``app-sync`` and ``webhook`` (a long-running server).

Exit codes matter once a scheduler runs the monitor, because the exit code
is all a scheduler sees:

- 0: every stream was handled. A gap (check) or a history cut off at
  the page cap (backfill) still counts as success; it is a warning about
  the data, not a failure of the run.
- 1: at least one stream failed, or the rate limit stopped the run early.
- 2: a configuration problem (broken ``sources.json``, corrupt
  ``state.json``, unknown ``--only`` id). Also what argparse uses for a
  mistyped command.

``envelope`` is not a monitoring run: it prints one event's envelope (the
JSON the agent receives) and exits 1 if that event can't be sent. ``notify``
exits 1 if any delivery failed (it is retried next run) and 2 for a broken
``subscribers.json`` or a missing dispatch token. ``app-status`` exits 2 when
the GitHub App isn't configured and 1 when GitHub refuses it; ``app-sync``
exits 1 if any repository or installation couldn't be processed.

The report goes to stdout; warnings (missing token, retries, gaps) go to
stderr, so the report can be saved or piped without them.
"""

import argparse
import json
import logging
import os
import sys
from datetime import datetime
from pathlib import Path

from bridgewatch_monitor.backfill import BackfillSummary, StreamBackfill, run_backfill
from bridgewatch_monitor.check import CheckSummary, StreamCheck, run_check
from bridgewatch_monitor.envelope import EnvelopeError, build_envelope
from bridgewatch_monitor.github import GitHubClient, GitHubError
from bridgewatch_monitor.github_app import GitHubApp, GitHubAppConfigError
from bridgewatch_monitor.installations import sync_installations
from bridgewatch_monitor.manifest import ManifestSummary, StreamManifest, run_manifest
from bridgewatch_monitor.models import Source
from bridgewatch_monitor.notify import (
    TOKEN_VARIABLE,
    NotifySummary,
    ReplayError,
    SubscriberError,
    load_subscribers,
    replay,
    run_notify,
)
from bridgewatch_monitor.registry import RegistryError, load_sources
from bridgewatch_monitor.review_backfill import backfill_reviews
from bridgewatch_monitor.store import Store, StoreError
from bridgewatch_monitor.subscribe import SubscribeError, discover, subscribe

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_CONFIG = 2


def main(argv: list[str] | None = None) -> int:
    """Run the command named in ``argv`` (default: ``sys.argv[1:]``) and return its exit code."""
    args = _build_parser().parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s: %(message)s", stream=sys.stderr)
    return args.handler(args)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bridgewatch-monitor",
        description="Watch upstream API specifications and SDKs on GitHub for changes.",
    )
    commands = parser.add_subparsers(title="commands", required=True, metavar="<command>")

    check = commands.add_parser(
        "check",
        help="record new commits and releases since the last run",
        description=(
            "Ask GitHub what changed on every stream in sources.json since the last run. "
            "New changes are appended to events.jsonl, every check to polls.jsonl, and "
            "state.json is updated. A stream's first check only records a baseline."
        ),
    )
    _add_common_options(check, "check")
    check.set_defaults(handler=_run_check_command)

    backfill = commands.add_parser(
        "backfill",
        help="record past commits and releases from GitHub's history",
        description=(
            "Read each stream's history from GitHub and append every past change not yet "
            "recorded to events.jsonl, marked origin=backfill. Safe to rerun. Does not change "
            "state.json or polls.jsonl. Avoid starting it at the top of the hour, when the "
            "scheduled check runs."
        ),
    )
    _add_common_options(backfill, "backfill")
    backfill.add_argument(
        "--since",
        type=_parse_since,
        metavar="DATE",
        help="only changes on or after this date (YYYY-MM-DD, UTC); default: all history",
    )
    backfill.set_defaults(handler=_run_backfill_command)

    manifest = commands.add_parser(
        "manifest",
        help="list new or changed documents for ingestion",
        description=(
            "Turn recorded changes into a manifest file (data/manifests/<time>.json) listing the "
            "document versions ingestion should load, per the documents rules in sources.json. "
            "First run: the current version of each document; later runs: only documents whose "
            "content changed since. Downloads no file content; ingestion does that."
        ),
    )
    _add_common_options(manifest, "process")
    manifest.set_defaults(handler=_run_manifest_command)
    from bridgewatch_monitor.security.cli import add_commands
    add_commands(commands)

    envelope = commands.add_parser(
        "envelope",
        help="print the JSON envelope the agent receives for one change",
        description=(
            "Print the change event envelope (contracts/change_event.v1.schema.json) for one "
            "event: the event from events.jsonl plus the document versions the manifests "
            "recorded for it. Pipe it to the agent: "
            "bridgewatch-monitor envelope <event_id> | bridgewatch-agent-handle-event -. "
            "Backfilled events are refused. Reads local files only."
        ),
    )
    envelope.add_argument(
        "event_id",
        help="the event's id from events.jsonl, or a unique prefix of at least 8 characters",
    )
    envelope.add_argument(
        "--data-dir",
        type=Path,
        metavar="PATH",
        help="data folder to read (default: $MONITOR_DATA_DIR, else monitor/data)",
    )
    envelope.set_defaults(handler=_run_envelope_command)

    subscribe = commands.add_parser(
        "subscribe",
        help="subscribe a GitHub repository to the changes its dependencies need",
        description=(
            "Read a repository's dependency files on GitHub (requirements*.txt, pyproject.toml, "
            "package.json), match its packages to the integrations in sources.json, and add or "
            "update its entry in subscribers.json, subscribed from now on. Uses "
            "BRIDGEWATCH_REPO_TOKEN if set (needed for private repositories), else GITHUB_TOKEN."
        ),
    )
    subscribe.add_argument("repository", help="owner/name on GitHub")
    subscribe.add_argument(
        "--delivery",
        choices=("hosted", "dispatch"),
        default="hosted",
        help="hosted: BridgeWatch analyzes and reports (default); dispatch: the repository's workflow does",
    )
    subscribe.add_argument(
        "--since",
        type=_parse_since,
        metavar="DATE",
        help="deliver changes detected from this date (YYYY-MM-DD, UTC) instead of from now; for testing",
    )
    subscribe.add_argument("--dry-run", action="store_true", help="show what was found; change nothing")
    subscribe.add_argument(
        "--subscribers",
        type=Path,
        metavar="PATH",
        help="subscriber list (default: subscribers.json in the data folder, i.e. $MONITOR_DATA_DIR or monitor/data)",
    )
    subscribe.set_defaults(handler=_run_subscribe_command)

    notify = commands.add_parser(
        "notify",
        help="send new changes to subscribed repositories (repository_dispatch)",
        description=(
            "For each live change a repository in subscribers.json subscribed to, send it a "
            "repository_dispatch (event type bridgewatch-upstream-change) whose payload is the "
            "change event envelope. Each delivery is recorded in data/notified.txt and sent once; "
            "failures are retried on the next run. Needs BRIDGEWATCH_DISPATCH_TOKEN, a token with "
            "write access to those repositories, except with --dry-run."
        ),
    )
    notify.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be sent; send and record nothing (no token needed)",
    )
    notify.add_argument(
        "--data-dir",
        type=Path,
        metavar="PATH",
        help="data folder for this run (default: $MONITOR_DATA_DIR, else monitor/data)",
    )
    notify.add_argument(
        "--subscribers",
        type=Path,
        metavar="PATH",
        help="subscriber list (default: subscribers.json in the data folder, i.e. $MONITOR_DATA_DIR or monitor/data)",
    )
    notify.set_defaults(handler=_run_notify_command)

    replay = commands.add_parser(
        "replay",
        help="deliver one already-detected release to one repository again (demos, testing)",
        description=(
            "Write the outbox message notify would write for one recorded release, for one "
            "hosted subscriber, ignoring its 'since' date, earlier deliveries and its pin. The "
            "hosted worker's next run analyzes it. If an issue for that release already exists, "
            "the worker updates it rather than opening a second one."
        ),
    )
    replay.add_argument("--repository", required=True, metavar="OWNER/NAME", help="a hosted subscriber")
    pick = replay.add_mutually_exclusive_group(required=True)
    pick.add_argument("--event", metavar="ID", help="an event id, or a unique prefix of one")
    pick.add_argument("--source", metavar="SOURCE_ID", help="that source's newest release, e.g. openai-python")
    replay.add_argument("--data-dir", type=Path, metavar="PATH",
                        help="data folder for this run (default: $MONITOR_DATA_DIR, else monitor/data)")
    replay.set_defaults(handler=_run_replay_command)

    app_status = commands.add_parser(
        "app-status",
        help="check that the GitHub App's ID and private key work, and list its installations",
        description=(
            "Log in as the BridgeWatch GitHub App (BRIDGEWATCH_APP_ID plus "
            "BRIDGEWATCH_APP_PRIVATE_KEY_PATH or BRIDGEWATCH_APP_PRIVATE_KEY) and print the App's "
            "permissions, webhook events and installations. With --repository, also find the "
            "installation covering that repository and mint a token for it. Tokens are never printed."
        ),
    )
    app_status.add_argument(
        "--repository",
        metavar="OWNER/NAME",
        help="also check that the App can get a token for this repository",
    )
    app_status.set_defaults(handler=_run_app_status_command)

    app_sync = commands.add_parser(
        "app-sync",
        help="make subscribers.json match the GitHub App's installations (repairs missed webhooks)",
        description=(
            "List every installation of the BridgeWatch GitHub App and the repositories it covers, "
            "read each one's dependency files, and subscribe, update or drop it. App subscriptions "
            "whose repository is no longer covered are removed. Subscriptions made by hand (no "
            "installation_id) are never removed; if the App covers one, it becomes an App subscription."
        ),
    )
    _add_subscribers_option(app_sync)
    app_sync.set_defaults(handler=_run_app_sync_command)

    backfill_reviews_command = commands.add_parser(
        "backfill-reviews",
        help="add the report and diff to review records made before they were saved (for the dashboard)",
        description=(
            "Read every review record in the outbox (reports.jsonl and reports/*.jsonl) that has no "
            "report, fetch its GitHub issue or pull request as the GitHub App, and save the body as the "
            "report (with its verdict) and a pull request's changed files as the diff. Records that "
            "have a report are left alone, so it is safe to run again. Run it where the App's key is "
            "(the webhook pod), between pipeline runs."
        ),
    )
    backfill_reviews_command.add_argument(
        "--data-dir", type=Path, default=None,
        help="data folder whose outbox to read (default: $MONITOR_DATA_DIR, else monitor/data)",
    )
    backfill_reviews_command.add_argument("--dry-run", action="store_true", help="fetch and count; write nothing")
    backfill_reviews_command.set_defaults(handler=_run_backfill_reviews_command)

    webhook = commands.add_parser(
        "webhook",
        help="run the server that receives the GitHub App's webhooks (runs until stopped)",
        description=(
            "Serve POST /webhook for the BridgeWatch GitHub App: verify each delivery's signature with "
            "BRIDGEWATCH_APP_WEBHOOK_SECRET, then keep subscribers.json in step with installs, "
            "uninstalls, dependency-file pushes and renames. Locally, forward deliveries to it with "
            "the smee client. Also needs the App credentials (see app-status)."
        ),
    )
    webhook.add_argument(
        "--host",
        default="127.0.0.1",
        help="address to listen on (default 127.0.0.1: this computer only; use 0.0.0.0 in a container)",
    )
    webhook.add_argument("--port", type=int, default=8787, help="port to listen on (default 8787)")
    _add_subscribers_option(webhook)
    webhook.set_defaults(handler=_run_webhook_command)
    return parser


def _add_subscribers_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--subscribers",
        type=Path,
        metavar="PATH",
        help="subscriber list (default: subscribers.json in the data folder, i.e. $MONITOR_DATA_DIR or monitor/data)",
    )


def _add_common_options(parser: argparse.ArgumentParser, verb: str) -> None:
    """Options every command shares."""
    parser.add_argument(
        "--only",
        action="append",
        metavar="SOURCE_ID",
        help=f"{verb} only this source (repeatable), e.g. --only stripe-openapi",
    )
    parser.add_argument(
        "--data-dir",
        type=Path,
        metavar="PATH",
        help="data folder for this run (default: $MONITOR_DATA_DIR, else monitor/data)",
    )


def _parse_since(text: str) -> str:
    """Turn ``2025-01-01`` into ``2025-01-01T00:00:00Z``, the format GitHub and the data files use."""
    try:
        day = datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a date like 2025-01-01") from None
    return day.strftime("%Y-%m-%dT00:00:00Z")


def _load_selected_sources(only: list[str] | None) -> tuple[list[Source], int]:
    """Load the registry; return all sources and how many streams ``only`` selects.

    Unknown ``--only`` ids are rejected here, before any request, with a
    message listing the valid ids (``run_check``/``run_backfill`` reject
    them too, less helpfully).

    Raises:
        RegistryError: Invalid registry or unknown id.
    """
    sources = load_sources()
    if only:
        known = [source.id for source in sources]
        unknown = sorted(set(only) - set(known))
        if unknown:
            raise RegistryError(f"unknown source id(s) {', '.join(unknown)}; known ids: {', '.join(known)}")
    selected_streams = sum(len(source.streams) for source in sources if not only or source.id in only)
    return sources, selected_streams


def _run_check_command(args: argparse.Namespace) -> int:
    """Handle ``bridgewatch-monitor check``."""
    try:
        sources, total_streams = _load_selected_sources(args.only)
        store = Store(args.data_dir)
        with GitHubClient.from_env() as github:
            summary = run_check(sources, store, github, only=args.only)
    except (RegistryError, StoreError) as error:
        # Expected configuration problems: one clear line, no traceback.
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG

    _print_report(summary, total_streams)
    return EXIT_FAILED if summary.errors or summary.rate_limited else EXIT_OK


def _run_backfill_command(args: argparse.Namespace) -> int:
    """Handle ``bridgewatch-monitor backfill``."""
    try:
        sources, total_streams = _load_selected_sources(args.only)
        store = Store(args.data_dir)
        with GitHubClient.from_env() as github:
            summary = run_backfill(sources, store, github, only=args.only, since=args.since)
    except (RegistryError, StoreError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG

    _print_backfill_report(summary, total_streams)
    return EXIT_FAILED if summary.errors or summary.rate_limited else EXIT_OK


def _run_manifest_command(args: argparse.Namespace) -> int:
    """Handle ``bridgewatch-monitor manifest``."""
    try:
        sources, total_streams = _load_selected_sources(args.only)
        store = Store(args.data_dir)
        with GitHubClient.from_env() as github:
            summary = run_manifest(sources, store, github, only=args.only)
    except (RegistryError, StoreError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG

    _print_manifest_report(summary, total_streams)
    return EXIT_FAILED if summary.errors or summary.rate_limited else EXIT_OK


def _run_envelope_command(args: argparse.Namespace) -> int:
    """Handle ``bridgewatch-monitor envelope``: JSON to stdout, problems to stderr."""
    try:
        envelope = build_envelope(args.event_id, Store(args.data_dir))
    except StoreError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG
    except EnvelopeError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_FAILED
    print(json.dumps(envelope, indent=2, ensure_ascii=False))
    return EXIT_OK


def _run_subscribe_command(args: argparse.Namespace) -> int:
    """Handle ``bridgewatch-monitor subscribe``."""
    token = os.environ.get("BRIDGEWATCH_REPO_TOKEN", "").strip() or os.environ.get("GITHUB_TOKEN", "").strip()
    try:
        sources = load_sources()
        with GitHubClient(token or None) as github:
            discovery = discover(args.repository, sources, github)
    except (RegistryError, SubscribeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG
    except GitHubError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_FAILED

    print(f"{discovery.repository} ({discovery.branch} at {discovery.commit[:7]}): "
          f"{_count(len(discovery.dependencies), 'package')} in {_count(len(discovery.files), 'dependency file')}")
    for integration, found in sorted(discovery.integrations.items()):
        uses = ", ".join(f"{d.name}{'==' + d.pinned if d.pinned else ''} in {d.path}" for d in found)
        print(f"  monitored  {integration}: {uses}")
    unmonitored = sorted({d.name for d in discovery.unmonitored})
    if unmonitored:
        shown = ", ".join(unmonitored[:12]) + (f", and {len(unmonitored) - 12} more" if len(unmonitored) > 12 else "")
        print(f"  not monitored yet: {shown}")
    if args.dry_run:
        print("Dry run: subscribers.json not changed.")
        return EXIT_OK
    subscribers_path = args.subscribers or Store().subscribers_path
    try:
        entry = subscribe(discovery, sources, delivery=args.delivery, path=subscribers_path, since=args.since)
    except (SubscribeError, SubscriberError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG
    print(f"Subscribed to {', '.join(entry['integrations'])} since {entry['since']} "
          f"({entry['delivery']} delivery) in {subscribers_path}.")
    return EXIT_OK


def _run_replay_command(args: argparse.Namespace) -> int:
    """Handle ``bridgewatch-monitor replay``."""
    try:
        sources = load_sources()
        store = Store(args.data_dir)
        subscribers = load_subscribers(sources, store.subscribers_path)
        event = replay(subscribers, store, args.repository, event_id=args.event, source_id=args.source)
    except (RegistryError, SubscriberError, StoreError, ReplayError, EnvelopeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG
    print(f"Queued {event.source_id} {event.ref} ({event.event_id[:12]}) for {args.repository}; "
          "the worker's next run analyzes it.")
    return EXIT_OK


def _run_notify_command(args: argparse.Namespace) -> int:
    """Handle ``bridgewatch-monitor notify``."""
    token = os.environ.get(TOKEN_VARIABLE, "").strip()
    try:
        sources = load_sources()
        store = Store(args.data_dir)
        subscribers = load_subscribers(sources, args.subscribers or store.subscribers_path)
        needs_token = any(subscriber.delivery == "dispatch" for subscriber in subscribers)
        if args.dry_run:
            summary = run_notify(sources, subscribers, store, None, dry_run=True)
        elif not needs_token:
            # Every subscriber is hosted: deliveries go to the outbox, no GitHub call.
            summary = run_notify(sources, subscribers, store, None)
        elif not token:
            print(
                f"error: set {TOKEN_VARIABLE} to a token with write access to the repositories "
                'subscribed with "delivery": "dispatch" (or use --dry-run)',
                file=sys.stderr,
            )
            return EXIT_CONFIG
        else:
            with GitHubClient(token) as github:
                summary = run_notify(sources, subscribers, store, github)
    except (RegistryError, SubscriberError, StoreError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG

    _print_notify_report(summary)
    return EXIT_FAILED if summary.failed or summary.rate_limited else EXIT_OK


# -- report ------------------------------------------------------------------


def _run_backfill_reviews_command(args: argparse.Namespace) -> int:
    """Handle ``bridgewatch-monitor backfill-reviews`` (see ``review_backfill.py``)."""
    outbox = Store(args.data_dir).outbox_dir
    try:
        with GitHubApp.from_env() as app:
            result = backfill_reviews(outbox, app, dry_run=args.dry_run)
    except GitHubAppConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    for line in result.skipped:
        print(f"  skipped {line}")
    verb = "would update" if args.dry_run else "updated"
    print(f"{result.filled} review(s) filled; {len(result.skipped)} skipped; {verb} "
          f"{len(result.files_changed)} file(s)")
    return 0


def _run_app_status_command(args: argparse.Namespace) -> int:
    """Handle ``bridgewatch-monitor app-status``.

    Each line proves one more link of the chain: the App JWT is accepted
    (App info), the App can see who installed it (installations), and, with
    ``--repository``, a token can be minted for that repository.
    """
    try:
        with GitHubApp.from_env() as app:
            info = app.app_info()
            print(f"App: {info.name} ({info.slug}), owned by {info.owner}; bot account {info.slug}[bot]")
            print(f"  page:        {info.url}")
            permissions = ", ".join(f"{name}={level}" for name, level in sorted(info.permissions.items()))
            print(f"  permissions: {permissions or 'none'}")
            print(f"  events:      {', '.join(info.events) or 'none'}")

            installations = app.installations()
            print(f"{_count(len(installations), 'installation')}")
            for installation in installations:
                state = "  SUSPENDED" if installation.suspended else ""
                print(f"  {installation.id}  {installation.account}  "
                      f"({installation.repository_selection} repositories){state}")

            if args.repository:
                installation_id = app.installation_for(args.repository)
                token = app.installation_token(installation_id, args.repository)
                print(f"{args.repository}: installation {installation_id}; token minted, "
                      f"expires {token.expires_at:%H:%M} UTC")
    except GitHubAppConfigError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG
    except GitHubError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_FAILED
    return EXIT_OK


def _run_app_sync_command(args: argparse.Namespace) -> int:
    """Handle ``bridgewatch-monitor app-sync``."""
    path = args.subscribers or Store().subscribers_path
    try:
        sources = load_sources()
        with GitHubApp.from_env() as app:
            summary = sync_installations(app, sources, path)
    except (RegistryError, GitHubAppConfigError, SubscriberError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG
    except GitHubError as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_FAILED
    for line in summary.changes:
        print(line)
    for repository in summary.manual:
        print(f"{repository}: subscribed by hand; the App isn't installed there (left as is)")
    for line in summary.errors:
        print(f"error: {line}", file=sys.stderr)
    print(f"Synced {path}: {_count(len(summary.changes), 'repository change')}, "
          f"{_count(len(summary.errors), 'error')}.")
    return EXIT_FAILED if summary.errors else EXIT_OK


def _run_webhook_command(args: argparse.Namespace) -> int:
    """Handle ``bridgewatch-monitor webhook``: check the configuration, then serve until stopped."""
    # Imported here so the other commands don't pay for loading the web stack.
    import uvicorn

    from bridgewatch_monitor.installations import request_review
    from bridgewatch_monitor.webhook import SECRET_VARIABLE, Context, create_app, route

    secret = os.environ.get(SECRET_VARIABLE, "").strip()
    if not secret:
        print(f"error: set {SECRET_VARIABLE} to the webhook secret from the App's settings page", file=sys.stderr)
        return EXIT_CONFIG
    try:
        sources = load_sources()
        app = GitHubApp.from_env()
    except (RegistryError, GitHubAppConfigError) as error:
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG
    context = Context(app=app, sources=sources, subscribers=args.subscribers or Store().subscribers_path)
    # Show what each delivery did; the other commands only show warnings.
    logging.getLogger("bridgewatch_monitor").setLevel(logging.INFO)
    print(f"Receiving GitHub App webhooks on http://{args.host}:{args.port}/webhook; "
          f"subscriptions in {context.subscribers}. Stop with Ctrl+C.", file=sys.stderr)
    try:
        uvicorn.run(create_app(secret, lambda event, payload: route(event, payload, context),
                               review=lambda repository: request_review(app, repository, sources, context.subscribers)),
                    host=args.host, port=args.port, log_level="warning")
    finally:
        app.close()
    return EXIT_OK


def _print_report(summary: CheckSummary, total_streams: int) -> None:
    """Print one line per stream checked, then a one-line total."""
    width = max((len(result.stream_key) for result in summary.results), default=0)
    for result in summary.results:
        print(f"{result.stream_key:<{width}}  {_describe(result)}")

    checked = len(summary.results)
    print()
    print(
        f"{_count(checked, 'stream')} checked: "
        f"{_count(summary.new_events, 'new event')}, {_count(summary.errors, 'error')}."
    )
    if summary.rate_limited:
        skipped = total_streams - checked
        print(
            f"Stopped early: GitHub rate limit reached (resets at {summary.reset_at or 'an unknown time'}); "
            f"{_count(skipped, 'stream')} not checked."
        )
    remaining = [r.poll.ratelimit_remaining for r in summary.results if r.poll.ratelimit_remaining is not None]
    if remaining:
        print(f"GitHub requests left this hour: {remaining[-1]}.")


def _print_notify_report(summary: NotifySummary) -> None:
    """Print one line per notification, then a one-line total."""
    verb = "would send" if summary.dry_run else "sent"
    for result in summary.results:
        event = result.notification.event
        label = f"{event.integration} {event.ref if event.stream == 'releases' else event.ref[:7]}"
        done = ("would queue" if summary.dry_run else "queued for hosted analysis") if (
            result.notification.delivery == "hosted"
        ) else verb
        outcome = f"ERROR  {result.error}" if result.error else done
        print(f"{label:<24} -> {result.notification.repository}  {outcome}")
    if summary.results:
        print()
    if summary.dry_run:
        print(f"Dry run: {_count(summary.sent, 'notification')} would be sent; nothing was sent or recorded.")
    else:
        print(f"{_count(summary.sent, 'notification')} delivered, {summary.failed} failed.")
    if summary.failed:
        print("Failed notifications are not recorded and will be tried again on the next run.")
    if summary.waiting:
        print(f"{_count(summary.waiting, 'event')} waiting for manifest to record their documents.")
    if summary.up_to_date:
        print(f"{_count(summary.up_to_date, 'delivery')} skipped: the repository already pins that version or newer.")
    if summary.rate_limited:
        print(f"Stopped early: GitHub rate limit reached (resets at {summary.reset_at or 'an unknown time'}).")


def _describe(result: StreamCheck) -> str:
    """The outcome of one stream's check, in a few words."""
    poll = result.poll
    if poll.error is not None:
        return f"ERROR  {poll.error}"
    if poll.baseline:
        return "baseline recorded"
    if poll.status == 304:
        return "not modified"
    text = f"{poll.new_events} new" if poll.new_events else "no new changes"
    if poll.gap:
        text += "  (gap: some changes may be missing)"
    return text


def _count(number: int, noun: str) -> str:
    """``1 error``, ``2 errors``."""
    return f"{number} {noun}{'' if number == 1 else 's'}"


def _print_backfill_report(summary: BackfillSummary, total_streams: int) -> None:
    """Print one line per stream backfilled, then a one-line total."""
    width = max((len(result.stream_key) for result in summary.results), default=0)
    for result in summary.results:
        print(f"{result.stream_key:<{width}}  {_describe_backfill(result)}")

    done = len(summary.results)
    print()
    print(
        f"{_count(done, 'stream')} backfilled: "
        f"{_count(summary.new_events, 'new event')} recorded, {_count(summary.errors, 'error')}."
    )
    if summary.rate_limited:
        print(
            f"Stopped early: GitHub rate limit reached (resets at {summary.reset_at or 'an unknown time'}); "
            f"{_count(total_streams - done, 'stream')} not backfilled. Rerun later; it continues where it can."
        )


def _describe_backfill(result: StreamBackfill) -> str:
    """The outcome of one stream's backfill, in a few words."""
    if result.error is not None:
        return f"ERROR  {result.error}"
    text = f"{len(result.events)} new  ({result.found} in history)"
    if not result.complete:
        text += "  (incomplete: history cut off at the page cap)"
    return text


def _print_manifest_report(summary: ManifestSummary, total_streams: int) -> None:
    """Print one line per stream, then where the manifest was written."""
    width = max((len(result.stream_key) for result in summary.results), default=0)
    for result in summary.results:
        print(f"{result.stream_key:<{width}}  {_describe_manifest(result)}")

    print()
    if summary.manifest_path is not None:
        print(f"Wrote {_count(summary.entries, 'document version')} to {summary.manifest_path}")
    else:
        print("Nothing new for ingestion; no manifest written.")
    if summary.errors:
        print(f"{_count(summary.errors, 'stream')} failed; rerun later to retry from where it stopped.")
    if summary.rate_limited:
        skipped = total_streams - len(summary.results)
        print(
            f"Stopped early: GitHub rate limit reached (resets at {summary.reset_at or 'an unknown time'}); "
            f"{_count(skipped, 'stream')} not processed."
        )


def _describe_manifest(result: StreamManifest) -> str:
    """The outcome of one stream's manifest step, in a few words."""
    if result.status == "watch only":
        return "watch only (no documents configured)"
    if result.status == "no events":
        return "no events recorded yet"
    text = (
        f"{_count(len(result.entries), 'document')}  "
        f"({_count(result.versions_checked, 'version')} checked, {result.unchanged} unchanged)"
    )
    if result.status == "error":
        text = f"ERROR  {result.error}" + (f"  [before the error: {text}]" if result.versions_checked else "")
    return text
