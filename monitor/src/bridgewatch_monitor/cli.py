"""Command-line entry point: ``bridgewatch-monitor <command>``.

This is a thin layer with no monitoring logic. It reads the options, builds
the pieces (registry, store, GitHub client), calls the command's function,
prints a short report and returns an exit code. ``check`` is the only
command so far; ``fetch`` and ``backfill`` will become further subcommands.

Exit codes matter once a scheduler runs the monitor, because the exit code
is all a scheduler sees:

- 0: every stream was checked. A gap still counts as success; it is a
  warning about the data, not a failure of the run.
- 1: at least one stream failed, or the rate limit stopped the run early.
- 2: a configuration problem (broken ``sources.json``, corrupt
  ``state.json``, unknown ``--only`` id). Also what argparse uses for a
  mistyped command.

The report goes to stdout; warnings (missing token, retries, gaps) go to
stderr, so the report can be saved or piped without them.
"""

import argparse
import logging
import sys
from pathlib import Path

from bridgewatch_monitor.check import CheckSummary, StreamCheck, run_check
from bridgewatch_monitor.github import GitHubClient
from bridgewatch_monitor.registry import RegistryError, load_sources
from bridgewatch_monitor.store import Store, StoreError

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
    check.add_argument(
        "--only",
        action="append",
        metavar="SOURCE_ID",
        help="check only this source (repeatable), e.g. --only stripe-openapi",
    )
    check.add_argument(
        "--data-dir",
        type=Path,
        metavar="PATH",
        help="data folder for this run (default: $MONITOR_DATA_DIR, else monitor/data)",
    )
    check.set_defaults(handler=_run_check_command)
    return parser


def _run_check_command(args: argparse.Namespace) -> int:
    """Handle ``bridgewatch-monitor check``."""
    try:
        sources = load_sources()
        if args.only:
            # Checked here, before any request, to give a helpful message
            # listing the valid ids. run_check rejects unknown ids too.
            known = [source.id for source in sources]
            unknown = sorted(set(args.only) - set(known))
            if unknown:
                raise RegistryError(f"unknown source id(s) {', '.join(unknown)}; known ids: {', '.join(known)}")
        selected = [source for source in sources if not args.only or source.id in args.only]
        store = Store(args.data_dir)
        with GitHubClient.from_env() as github:
            summary = run_check(sources, store, github, only=args.only)
    except (RegistryError, StoreError) as error:
        # Expected configuration problems: one clear line, no traceback.
        print(f"error: {error}", file=sys.stderr)
        return EXIT_CONFIG

    total_streams = sum(len(source.streams) for source in selected)
    _print_report(summary, total_streams)
    return EXIT_FAILED if summary.errors or summary.rate_limited else EXIT_OK


# -- report ------------------------------------------------------------------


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
