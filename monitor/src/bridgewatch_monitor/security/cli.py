"""Security CLI and fixed-interval worker, separate from release polling."""

import argparse
import fcntl
import json
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import httpx

from bridgewatch_monitor.security.check import load_config, run_security_check
from bridgewatch_monitor.security.feeds import Feeds
from bridgewatch_monitor.security.inventory import SecurityError
from bridgewatch_monitor.security.policy import timestamp, upgrade_gate
from bridgewatch_monitor.security.report import present_report, render_text, report_snapshot
from bridgewatch_monitor.security.store import SecurityStore
from bridgewatch_monitor.store import default_data_dir


def positive(value: str) -> int:
    number = int(value)
    if number <= 0:
        raise argparse.ArgumentTypeError("must be positive")
    return number


def add_commands(commands):
    for name in ("security-check", "security-watch"):
        parser = commands.add_parser(name, help="scan dependencies for vulnerabilities" if name.endswith("check") else "run independent fixed-interval security scans")
        parser.add_argument("--repo", action="append", default=[], metavar="ID=PATH", help="repository identity and source root (repeatable)")
        parser.add_argument("--repos-dir", type=Path, help="uploaded repositories: <id>/src, discovered each scan")
        parser.add_argument("--config", type=Path, help="operator-owned vendor mappings and feeds")
        parser.add_argument("--data-dir", type=Path)
        parser.add_argument("--format", choices=("text", "json", "raw"), default="text",
                            help="readable report (default), frontend JSON, or original machine output")
        if name == "security-watch":
            parser.add_argument("--interval", type=positive, default=300, help="fixed cadence in seconds (default 300)")
        parser.set_defaults(handler=run_watch if name.endswith("watch") else run_check)
    status = commands.add_parser("security-status", help="read security health and repository findings")
    status.add_argument("--data-dir", type=Path)
    status.add_argument("--repo-id")
    status.add_argument("--max-age", type=positive, default=900)
    status.add_argument("--format", choices=("text", "json", "raw"), default="text")
    status.set_defaults(handler=run_status)
    events = commands.add_parser("security-events", help="read durable scheduler events after a sequence number")
    events.add_argument("--data-dir", type=Path)
    events.add_argument("--after", type=int, default=0)
    events.set_defaults(handler=run_events)
    gate = commands.add_parser("security-gate", help="evaluate release waiting period and mandatory validation")
    for name in ("installed", "candidate", "validation"):
        gate.add_argument("--" + name, type=Path, required=True)
    gate.add_argument("--released-at", required=True, help="ISO timestamp with timezone")
    gate.add_argument("--hold-hours", type=positive, default=72)
    gate.add_argument("--max-age", type=positive, default=900)
    gate.set_defaults(handler=run_gate)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def repositories(args) -> dict[str, Path]:
    repos = {}
    for spec in args.repo:
        repo_id, sep, path = spec.partition("=")
        if not sep or not repo_id or not path or repo_id in repos:
            raise SecurityError("--repo must be a unique ID=PATH")
        repos[repo_id] = Path(path)
    if args.repos_dir:
        if args.repos_dir.is_symlink() or not args.repos_dir.is_dir():
            raise SecurityError("--repos-dir must be an existing directory, not a symlink")
        for path in sorted(args.repos_dir.iterdir()):
            if path.is_symlink() or not path.is_dir():
                continue
            if path.name in repos:
                raise SecurityError(f"duplicate repository ID {path.name}")
            # Missing src is a coverage failure, rather than a skipped repository.
            repos[path.name] = path / "src"
    if not args.repo and not args.repos_dir:
        raise SecurityError("provide --repo ID=PATH or --repos-dir PATH")
    return repos


@contextmanager
def scanner_lock(directory: Path):
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / "security.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SecurityError("another security check is running for this data directory") from None
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def run_check(args) -> int:
    directory = args.data_dir or default_data_dir()
    try:
        with scanner_lock(directory):
            store = SecurityStore(directory)
            try:
                with httpx.Client(timeout=60, follow_redirects=False) as client:
                    result = run_security_check(repositories(args), load_config(args.config), store, Feeds(store, client), now())
                if args.format == "raw":
                    print(json.dumps(result, sort_keys=True), flush=True)
                else:
                    _print_report(store, args.format)
                return 1 if not result["complete"] else 3 if result["emergencies"] else 0
            except Exception as error:
                store.put("last_run", {"checked_at": now(), "complete": False, "errors": [{"source": "worker", "error": str(error)}]})
                raise
            finally:
                store.close()
    except (OSError, ValueError) as error:
        print(f"security error: {error}", file=sys.stderr, flush=True)
        return 2


def run_watch(args) -> int:
    if not 60 <= args.interval <= 600:
        print("security-watch interval must be between 60 and 600 seconds", file=sys.stderr)
        return 2
    try:
        while True:
            started = time.monotonic()
            run_check(args)  # Vulnerabilities and source failures do not stop the worker.
            time.sleep(max(1, args.interval - (time.monotonic() - started)))
    except KeyboardInterrupt:
        return 0


def run_status(args) -> int:
    store = SecurityStore(args.data_dir or default_data_dir())
    try:
        run = store.get("last_run", {})
        if args.format != "raw":
            report = _print_report(store, args.format, repo_id=args.repo_id, max_age=args.max_age)
            relevant = report["repositories"] if args.repo_id else [r for r in report["repositories"] if r["status"] != "inactive"]
            healthy = report["status"] == "complete" and all(r["status"] == "complete" for r in relevant)
            return 0 if healthy and (not args.repo_id or report["repositories"]) else 1
        result = store.get("scan:" + args.repo_id) if args.repo_id else {**run, "scans": store.scans()}
        if not result or not run.get("checked_at"):
            print(json.dumps({"complete": False, "errors": ["no security scan recorded"]}))
            return 1
        current = timestamp(now())
        age = (current - timestamp(result["checked_at"])).total_seconds()
        result["stale"] = not 0 <= age <= args.max_age
        # A worker-level failure invalidates older per-repository snapshots too.
        result["complete"] = bool(result.get("complete") and run.get("complete") and not result["stale"])
        if args.repo_id and args.repo_id not in run.get("repo_ids", []):
            result["complete"] = False
            result["monitoring_error"] = "repository is not in the latest worker inventory"
        print(json.dumps(result, sort_keys=True))
        return 0 if result["complete"] else 1
    finally:
        store.close()


def _print_report(store, output_format, *, repo_id=None, max_age=900):
    snapshot = store.get("security_report") or report_snapshot([], {})
    report = present_report(snapshot, now=now(), max_age=max_age, repo_id=repo_id)
    if repo_id and not report["repositories"]:
        report["errors"].append({"source": "inventory", "error": f"No saved scan for repository {repo_id}"})
        report["status"] = "not_scanned"
    print(json.dumps(report, indent=2) if output_format == "json" else render_text(report), flush=True)
    return report


def run_events(args) -> int:
    store = SecurityStore(args.data_dir or default_data_dir())
    try:
        events = store.events(args.after)
        print(json.dumps({"events": events, "next_after": events[-1]["sequence"] if events else args.after}))
        return 0
    finally:
        store.close()


def run_gate(args) -> int:
    try:
        result = upgrade_gate(json.loads(args.installed.read_text()), json.loads(args.candidate.read_text()),
                              validation=json.loads(args.validation.read_text()), released_at=args.released_at,
                              now=now(), hold_hours=args.hold_hours, max_age_seconds=args.max_age)
        print(json.dumps(result))
        return 0 if result["allowed"] else 3
    except (OSError, ValueError, KeyError, TypeError) as error:
        print(f"security gate input error: {error}", file=sys.stderr)
        return 2
