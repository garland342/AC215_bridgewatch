"""Evaluation harness for Bridgewatch's reviews: ``bridgewatch-agent-eval``.

It answers "are the reviews and proposed fixes correct?" on a fixed set of
labeled cases, rather than "did the pipeline run?". Each case
(``agent/evaluation/cases/<id>/``) is a small repository snapshot plus one
upgrade (package, from -> to), or several reviewed together as "Review now"
does (``packages``, each labeled with its own decision), labeled with what a
correct review does:

- ``decision``: ``affected`` (code must change), ``not_affected``, or
  ``blocked`` (the upgrade should not be made yet, e.g. it needs a newer
  Python, or the target release was yanked);
- ``files``: the files a correct fix edits;
- ``checks``: text that must be absent / present in those files afterwards
  (e.g. ``Field(regex=`` gone, ``pattern=`` present, the pin updated);
- ``unchanged``: files a correct review leaves alone (decoys, the code of a
  package that isn't affected); editing one is a "collateral edit";
- optionally a ``test``: a fail-to-pass test run in Docker with the target
  version installed and no network (``--run-tests``), and a ``reference/``
  folder with a correct fix, used by ``--check-cases`` to prove the labels.

The harness runs the same review the hosted worker runs for "Review now"
(``onboarding.build_onboarding_task`` + ``create_onboarding_tools`` +
``edits.create_edit_tools`` + ``run_agent``) on a fresh git copy of the case,
in one or more configurations:

- ``full``: everything production has (code reading, documentation search,
  SDK code diff, registry facts, ``propose_edit``);
- ``model-only``: code reading and ``propose_edit`` only, so the model must
  rely on what it already knows about the package. The baseline the
  proposal compares against.

Scores per case: the verdict (from the report's ``Verdict:`` line) against
the label; whether a pull request would open (edits outside dependency
files) when none should (an "unnecessary PR") or none opened when one
should; which files were edited; the checks; the test; time and tool calls.
Results go to ``agent/evaluation/results/<time>/`` as ``results.json`` and a
markdown ``summary.md`` (or straight into ``--run-dir``). Each result keeps
the test's output and the diff of the proposed edits, so a failure can be
diagnosed without running the review again. ``--metrics`` also writes the
headline numbers per configuration as JSON: the DVC stage ``agent-eval``
(``dvc.yaml``) tracks that file.

Each case costs one agent run per configuration and repeat (minutes, model
calls), so it runs on demand, not in CI. ``--check-cases`` needs no model.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from bridgewatch_agent.edits import ProposedChanges, create_edit_tools, parse_verdict
from bridgewatch_agent.handle_event import run_agent
from bridgewatch_agent.onboarding import BehindPackage, build_onboarding_task, create_onboarding_tools

EVALUATION_ROOT = Path(__file__).resolve().parents[2] / "evaluation"
DECISIONS = ("affected", "not_affected", "blocked")
# Defaults so a laptop run matches production; each can be overridden in the environment.
DEFAULT_ENVIRONMENT = {
    "GOOGLE_GENAI_USE_VERTEXAI": "True",
    "GOOGLE_CLOUD_PROJECT": "bridgewatch-511901",
    "GOOGLE_CLOUD_LOCATION": "us",
    # The deployed backend's search, through the dashboard's /api route.
    "BRIDGEWATCH_RAG_URL": "https://bridgewatch.dev/api",
}
TEST_TIMEOUT_SECONDS = 600

Runner = Callable[..., Awaitable[tuple[str, Counter[str]]]]


# -- cases --------------------------------------------------------------------


@dataclass(frozen=True)
class Check:
    file: str
    absent: tuple[str, ...] = ()
    present: tuple[str, ...] = ()


@dataclass(frozen=True)
class CaseTest:
    python: str  # the Docker image's Python version, e.g. "3.11"
    command: str  # run in the repository root, e.g. "python -m pytest -q"


@dataclass(frozen=True)
class Case:
    id: str
    description: str
    packages: tuple[BehindPackage, ...]  # reviewed together, as "Review now" does
    decision: str  # the review's overall verdict: affected if any package is
    files: tuple[str, ...]
    checks: tuple[Check, ...]
    test: CaseTest | None
    root: Path  # the case folder: case.json, repo/, reference/
    unchanged: tuple[str, ...] = ()  # files a correct review must not edit
    # Each package's own label, when the case lists several (informational).
    package_decisions: tuple[str, ...] = ()

    @property
    def package(self) -> BehindPackage:
        """The first (usually only) package."""
        return self.packages[0]

    @property
    def repo(self) -> Path:
        return self.root / "repo"

    @property
    def reference(self) -> Path:
        return self.root / "reference"


def load_case(root: Path) -> Case:
    """Read and validate ``root/case.json``.

    Raises:
        ValueError: The case file is malformed.
    """
    data = json.loads((root / "case.json").read_text(encoding="utf-8"))
    entries = data["packages"] if "packages" in data else [data["package"]]
    expected = data["expected"]
    if expected["decision"] not in DECISIONS:
        raise ValueError(f"{root.name}: decision must be one of {DECISIONS}")
    if not (root / "repo").is_dir():
        raise ValueError(f"{root.name}: missing repo/")
    files = tuple(expected.get("files", ()))
    if (expected["decision"] == "affected") != bool(files):
        raise ValueError(f"{root.name}: an affected case lists the files to fix, and only an affected one")
    decisions = tuple(entry["decision"] for entry in entries if "decision" in entry)
    if decisions:
        if len(decisions) != len(entries) or any(d not in DECISIONS for d in decisions):
            raise ValueError(f"{root.name}: label every package with a decision, or none")
        # The one verdict line covers the whole review: affected wins, then blocked.
        overall = next((d for d in ("affected", "blocked") if d in decisions), "not_affected")
        if overall != expected["decision"]:
            raise ValueError(f"{root.name}: the packages' decisions make the review {overall}")
    unchanged = tuple(expected.get("unchanged", ()))
    if set(unchanged) & set(files):
        raise ValueError(f"{root.name}: a file can't be both fixed and unchanged")
    test = data.get("test")
    return Case(
        id=root.name,
        description=data["description"],
        packages=tuple(
            BehindPackage(
                integration=entry["integration"], ecosystem=entry.get("ecosystem", "pypi"),
                package=entry["package"], version=entry["from"], latest=entry["to"],
                upstream=entry["upstream"], tag_prefix=entry.get("tag_prefix"),
            )
            for entry in entries
        ),
        decision=expected["decision"],
        files=files,
        checks=tuple(Check(c["file"], tuple(c.get("absent", ())), tuple(c.get("present", ())))
                     for c in expected.get("checks", ())),
        test=CaseTest(test["python"], test["command"]) if test else None,
        root=root,
        unchanged=unchanged,
        package_decisions=decisions,
    )


def load_cases(root: Path, ids: Sequence[str] = ()) -> list[Case]:
    """All cases under ``root`` (sorted), or only ``ids``."""
    folders = sorted(path for path in root.iterdir() if (path / "case.json").exists())
    if ids:
        known = {path.name: path for path in folders}
        missing = [case_id for case_id in ids if case_id not in known]
        if missing:
            raise ValueError(f"unknown case(s): {', '.join(missing)}")
        folders = [known[case_id] for case_id in ids]
    return [load_case(path) for path in folders]


def checkout(source: Path, destination: Path) -> str:
    """Copy ``source`` to ``destination`` as a one-commit git repository; return the commit.

    ``propose_edit`` only accepts files tracked by git, as in a real clone.
    """
    shutil.copytree(source, destination)
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(destination), *args], check=True,
                              capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    git("add", ".")
    git("-c", "user.name=bridgewatch-eval", "-c", "user.email=eval@bridgewatch.invalid", "commit", "-qm", "case")
    return git("rev-parse", "HEAD")


# -- configurations and the review ----------------------------------------------


@dataclass(frozen=True)
class Configuration:
    name: str
    upstream_tools: bool  # check_package_versions, compare_package_versions
    retrieval: bool  # search_documentation


CONFIGURATIONS = {
    "full": Configuration("full", upstream_tools=True, retrieval=True),
    "model-only": Configuration("model-only", upstream_tools=False, retrieval=False),
}


@dataclass
class Review:
    report: str
    tool_calls: Counter[str]
    changes: ProposedChanges
    seconds: float
    original: dict[str, str]  # each checked file's text before the review


def review(case: Case, configuration: Configuration, *, runner: Runner = run_agent, token: str = "") -> Review:
    """Run one review of ``case`` the way "Review now" does, in ``configuration``.

    Raises:
        RuntimeError: The agent run failed (model, network).
    """
    packages = list(case.packages)
    task = build_onboarding_task(f"evaluation/{case.id}", packages, can_propose_edits=True,
                                 upstream_tools=configuration.upstream_tools)
    tools = create_onboarding_tools(packages, token=token) if configuration.upstream_tools else ()
    with tempfile.TemporaryDirectory(prefix=f"bridgewatch-eval-{case.id}-") as temporary:
        workspace = Path(temporary) / "repository"
        checkout(case.repo, workspace)
        original = {check.file: _read(workspace / check.file) for check in case.checks}
        propose_edit, changes = create_edit_tools(workspace)
        started = time.monotonic()
        try:
            report, tool_calls = asyncio.run(
                runner(task, workspace, (*tools, propose_edit), retrieval=configuration.retrieval)
            )
        except Exception as error:  # Vertex AI, network, credentials
            raise RuntimeError(f"agent run failed: {type(error).__name__}: {error}") from error
        seconds = time.monotonic() - started
    return Review(report, tool_calls, changes, seconds, original)


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (FileNotFoundError, UnicodeDecodeError):
        return ""


# -- scoring ----------------------------------------------------------------------


@dataclass
class Score:
    case: str
    configuration: str
    repeat: int
    expected: str
    verdict: str | None  # from the report's "Verdict:" line
    pull_request: bool  # edits outside dependency files: the worker would open a PR
    decision_correct: bool
    unnecessary_pr: bool  # a PR although nothing had to change
    missed_pr: bool  # no PR although code had to change
    files_expected: list[str]
    files_edited: list[str]
    files_found: bool  # every expected file was edited
    collateral: list[str]  # files edited that the case says must stay unchanged
    checks_passed: int
    checks_total: int
    test: str  # passed / failed / error / skipped
    fix_correct: bool | None  # affected cases: PR + all checks + no collateral (+ test, if run); else None
    seconds: float
    tool_calls: dict[str, int]
    report: str = field(repr=False, default="")
    diff: list[dict[str, str]] = field(repr=False, default_factory=list)  # the proposed edits, unified diff
    test_output: str = field(repr=False, default="")  # the end of the test's log


def check_text(text: str, check: Check) -> bool:
    return all(snippet not in text for snippet in check.absent) and all(snippet in text for snippet in check.present)


def score(case: Case, configuration: str, repeat: int, result: Review, test: str = "skipped",
          test_output: str = "") -> Score:
    """Score one review against ``case``'s labels."""
    verdict = parse_verdict(result.report)
    pull_request = result.changes.changes_code
    edited = sorted(result.changes.files)
    final = {check.file: result.changes.files.get(check.file, result.original.get(check.file, ""))
             for check in case.checks}
    passed = sum(check_text(final[check.file], check) for check in case.checks)
    affected = case.decision == "affected"
    files_found = set(case.files) <= set(edited)
    collateral = sorted(set(edited) & set(case.unchanged))
    fix_correct = None
    if affected:
        fix_correct = (pull_request and files_found and not collateral and passed == len(case.checks)
                       and test in ("passed", "skipped"))
    return Score(
        case=case.id, configuration=configuration, repeat=repeat, expected=case.decision, verdict=verdict,
        pull_request=pull_request, decision_correct=verdict == case.decision,
        unnecessary_pr=pull_request and not affected, missed_pr=affected and not pull_request,
        files_expected=list(case.files), files_edited=edited, files_found=files_found, collateral=collateral,
        checks_passed=passed, checks_total=len(case.checks), test=test, fix_correct=fix_correct,
        seconds=round(result.seconds, 1), tool_calls=dict(result.tool_calls), report=result.report,
        diff=result.changes.diffs(), test_output=test_output,
    )


# -- tests in Docker ------------------------------------------------------------------


@dataclass(frozen=True)
class CaseTestRun:
    status: str  # passed / failed / error / skipped
    output: str = ""  # the end of the build or test log


# The end of a test log kept in results.json: pytest's failure summary is last.
MAX_TEST_OUTPUT_CHARS = 6_000


def run_case_test(case: Case, files: dict[str, str], *, run: Callable[..., Any] = subprocess.run) -> CaseTestRun:
    """Run ``case``'s test on its repository with ``files`` applied, the target version installed.

    The repository's own ``tests/`` are restored from the case after the
    edits, so a fix cannot pass by changing the test (the proposal's
    "protected evaluator tests"). Dependencies are installed while building
    the image (network on); the test then runs with ``--network none``.

    Returns:
        The status: ``passed``, ``failed`` (the test ran and failed),
        ``error`` (the image did not build, e.g. conflicting pins) or
        ``skipped`` (no test); and the end of the log that decided it.
    """
    if case.test is None:
        return CaseTestRun("skipped")
    with tempfile.TemporaryDirectory(prefix=f"bridgewatch-eval-test-{case.id}-") as temporary:
        root = Path(temporary) / "app"
        shutil.copytree(case.repo, root)
        for path, text in files.items():
            (root / path).write_text(text, encoding="utf-8")
        if (case.repo / "tests").is_dir():
            shutil.rmtree(root / "tests", ignore_errors=True)
            shutil.copytree(case.repo / "tests", root / "tests")
        targets = " ".join(f"{package.package}=={package.latest}" for package in case.packages)
        (root / "Dockerfile").write_text("\n".join([
            f"FROM python:{case.test.python}-slim",
            "WORKDIR /app",
            "COPY . /app",
            "RUN pip install --no-cache-dir -q --disable-pip-version-check -r requirements.txt pytest",
            # The upgrades under test, whatever the requirements file says.
            f"RUN pip install --no-cache-dir -q --disable-pip-version-check {targets}",
            "",
        ]))
        image = f"bridgewatch-eval-{case.id}".lower()
        built = run(["docker", "build", "-q", "-t", image, str(root)], capture_output=True, text=True,
                    timeout=TEST_TIMEOUT_SECONDS)
        if built.returncode != 0:
            return CaseTestRun("error", _tail(built))
        tested = run(["docker", "run", "--rm", "--network", "none", image, "sh", "-c", case.test.command],
                     capture_output=True, text=True, timeout=TEST_TIMEOUT_SECONDS)
        return CaseTestRun("passed" if tested.returncode == 0 else "failed", _tail(tested))


def _tail(completed: Any) -> str:
    """The last ``MAX_TEST_OUTPUT_CHARS`` of a finished command's output and errors."""
    text = f"{getattr(completed, 'stdout', '') or ''}{getattr(completed, 'stderr', '') or ''}"
    return text[-MAX_TEST_OUTPUT_CHARS:]


def check_cases(cases: Sequence[Case], *, run_tests: bool, run: Callable[..., Any] = subprocess.run) -> list[str]:
    """Validate the labels without a model; return the problems found (empty: all good).

    - a ``reference/`` fix must pass every check, and the original repository
      must fail at least one (otherwise the checks prove nothing);
    - with ``run_tests``: the test must fail on the original repository at
      the target version and pass with the reference fix (fail-to-pass); for
      a case that is not affected, the original must pass (pass-to-pass).
    """
    problems = []
    for case in cases:
        original = {check.file: _read(case.repo / check.file) for check in case.checks}
        reference = {path.relative_to(case.reference).as_posix(): path.read_text(encoding="utf-8")
                     for path in case.reference.rglob("*") if path.is_file()} if case.reference.is_dir() else {}
        if case.decision == "affected":
            if not reference:
                problems.append(f"{case.id}: an affected case needs a reference/ fix")
                continue
            fixed = {**original, **reference}
            if set(reference) & set(case.unchanged):
                problems.append(f"{case.id}: the reference fix edits a file that must stay unchanged")
            if not all(check_text(fixed.get(check.file, ""), check) for check in case.checks):
                problems.append(f"{case.id}: the reference fix fails a check")
            if all(check_text(original[check.file], check) for check in case.checks):
                problems.append(f"{case.id}: the original already passes every check")
        if run_tests and case.test is not None:
            before = run_case_test(case, {}, run=run).status
            expected_before = "failed" if case.decision == "affected" else "passed"
            if before != expected_before:
                problems.append(f"{case.id}: test on the original is {before}, expected {expected_before}")
            if case.decision == "affected":
                after = run_case_test(case, reference, run=run).status
                if after != "passed":
                    problems.append(f"{case.id}: test with the reference fix is {after}, expected passed")
    return problems


# -- summary --------------------------------------------------------------------


def summarize(scores: Sequence[Score]) -> str:
    """A markdown table per configuration, then one line per case."""
    lines = ["# Bridgewatch evaluation", ""]
    configurations = list(dict.fromkeys(s.configuration for s in scores))
    lines += ["| Configuration | Decision accuracy | Correct fixes (affected) | Unnecessary PRs | Missed PRs |"
              " Collateral edits | Checks passed | Tests passed | Mean time | Mean tool calls |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for name in configurations:
        rows = [s for s in scores if s.configuration == name]
        affected = [s for s in rows if s.expected == "affected"]
        others = [s for s in rows if s.expected != "affected"]
        tested = [s for s in rows if s.test != "skipped"]
        lines.append("| " + " | ".join([
            name,
            _ratio(sum(s.decision_correct for s in rows), len(rows)),
            _ratio(sum(bool(s.fix_correct) for s in affected), len(affected)),
            _ratio(sum(s.unnecessary_pr for s in others), len(others)),
            _ratio(sum(s.missed_pr for s in affected), len(affected)),
            _ratio(sum(bool(s.collateral) for s in rows), len(rows)),
            _ratio(sum(s.checks_passed for s in affected), sum(s.checks_total for s in affected)),
            _ratio(sum(s.test == "passed" for s in tested), len(tested)) if tested else "not run",
            f"{sum(s.seconds for s in rows) / len(rows):.0f} s",
            f"{sum(sum(s.tool_calls.values()) for s in rows) / len(rows):.1f}",
        ]) + " |")
    lines += ["", "| Case | Configuration | Run | Expected | Verdict | PR | Files | Checks | Test | Time |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for s in scores:
        lines.append(f"| {s.case} | {s.configuration} | {s.repeat} | {s.expected} | {s.verdict or '(none)'}"
                     f"{'' if s.decision_correct else ' ✗'} | {'yes' if s.pull_request else 'no'}"
                     f"{' ✗' if s.unnecessary_pr or s.missed_pr else ''} |"
                     f" {', '.join(f + (' ✗' if f in s.collateral else '') for f in s.files_edited) or '-'} |"
                     f" {s.checks_passed}/{s.checks_total} | {s.test} | {s.seconds:.0f} s |")
    return "\n".join(lines) + "\n"


def metrics(scores: Sequence[Score]) -> dict[str, dict[str, float | int | None]]:
    """The headline numbers per configuration, as fractions (for DVC's metrics files).

    The same quantities as the summary table: ``dvc metrics diff`` compares
    them between commits, so a prompt or tool change comes with numbers.
    """
    result: dict[str, dict[str, float | int | None]] = {}
    for name in dict.fromkeys(s.configuration for s in scores):
        rows = [s for s in scores if s.configuration == name]
        affected = [s for s in rows if s.expected == "affected"]
        others = [s for s in rows if s.expected != "affected"]
        tested = [s for s in rows if s.test != "skipped"]
        result[name] = {
            "runs": len(rows),
            "decision_accuracy": _fraction(sum(s.decision_correct for s in rows), len(rows)),
            "correct_fixes": _fraction(sum(bool(s.fix_correct) for s in affected), len(affected)),
            "unnecessary_prs": _fraction(sum(s.unnecessary_pr for s in others), len(others)),
            "missed_prs": _fraction(sum(s.missed_pr for s in affected), len(affected)),
            "collateral_edits": _fraction(sum(bool(s.collateral) for s in rows), len(rows)),
            "checks_passed": _fraction(sum(s.checks_passed for s in affected), sum(s.checks_total for s in affected)),
            "tests_passed": _fraction(sum(s.test == "passed" for s in tested), len(tested)),
            "mean_seconds": round(sum(s.seconds for s in rows) / len(rows), 1),
            "mean_tool_calls": round(sum(sum(s.tool_calls.values()) for s in rows) / len(rows), 1),
        }
    return result


def _fraction(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _ratio(numerator: int, denominator: int) -> str:
    return f"{numerator}/{denominator} ({numerator / denominator:.0%})" if denominator else "n/a"


# -- command ----------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bridgewatch-agent-eval",
        description="Evaluate Bridgewatch's reviews and proposed fixes on labeled cases (agent/evaluation/).",
    )
    parser.add_argument("--cases", type=Path, default=EVALUATION_ROOT / "cases", metavar="DIR")
    parser.add_argument("--case", action="append", default=[], metavar="ID", help="only this case (repeatable)")
    parser.add_argument("--config", action="append", choices=sorted(CONFIGURATIONS), metavar="NAME",
                        help=f"configuration(s) to run: {', '.join(CONFIGURATIONS)} (default: all)")
    parser.add_argument("--repeats", type=int, default=1, metavar="N", help="runs per case and configuration")
    parser.add_argument("--run-tests", action="store_true", help="also run each case's test in Docker")
    parser.add_argument("--check-cases", action="store_true",
                        help="validate the labels (reference fixes, and tests with --run-tests); no model")
    parser.add_argument("--cases-only", default="all", metavar="A,B",
                        help='case ids as one comma-separated list, or "all" (what dvc.yaml passes)')
    parser.add_argument("--configs", default="", metavar="A,B",
                        help="configurations as one comma-separated list (what dvc.yaml passes from params.yaml)")
    parser.add_argument("--out", type=Path, default=EVALUATION_ROOT / "results", metavar="DIR",
                        help="results go to a new timestamped folder inside DIR")
    parser.add_argument("--run-dir", type=Path, metavar="DIR",
                        help="write results straight into DIR (replacing them) instead of a timestamped folder")
    parser.add_argument("--metrics", type=Path, metavar="FILE", help="also write the headline numbers as JSON")
    args = parser.parse_args(argv)
    named = [name.strip() for name in args.configs.split(",") if name.strip()]
    unknown = [name for name in named if name not in CONFIGURATIONS]
    if unknown:
        parser.error(f"unknown configuration(s) {unknown}; use {', '.join(CONFIGURATIONS)}")
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")

    try:
        only = [] if args.cases_only.strip() in ("", "all") else [
            name.strip() for name in args.cases_only.split(",") if name.strip()]
        cases = load_cases(args.cases, [*args.case, *only])
    except (OSError, ValueError, KeyError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    if args.check_cases:
        problems = check_cases(cases, run_tests=args.run_tests)
        for problem in problems:
            print(f"problem: {problem}", file=sys.stderr)
        print(f"{len(cases)} case(s) checked, {len(problems)} problem(s)", file=sys.stderr)
        return 1 if problems else 0

    for name, value in DEFAULT_ENVIRONMENT.items():
        os.environ.setdefault(name, value)
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    configurations = [CONFIGURATIONS[name] for name in (args.config or named or CONFIGURATIONS)]
    scores: list[Score] = []
    failures = 0
    for case in cases:
        for configuration in configurations:
            for repeat in range(1, args.repeats + 1):
                label = f"{case.id} [{configuration.name}, run {repeat}]"
                print(f"reviewing {label}…", file=sys.stderr)
                try:
                    result = review(case, configuration, runner=run_agent, token=token)
                except RuntimeError as error:
                    failures += 1
                    print(f"  failed: {error}", file=sys.stderr)
                    continue
                test = run_case_test(case, result.changes.files) if args.run_tests else CaseTestRun("skipped")
                scored = score(case, configuration.name, repeat, result, test.status, test.output)
                scores.append(scored)
                print(f"  verdict {scored.verdict}, PR {'yes' if scored.pull_request else 'no'},"
                      f" checks {scored.checks_passed}/{scored.checks_total}, test {test.status}", file=sys.stderr)
    if not scores:
        print("no results", file=sys.stderr)
        return 1
    folder = args.run_dir or args.out / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "results.json").write_text(json.dumps([asdict(s) for s in scores], indent=2) + "\n")
    summary = summarize(scores)
    (folder / "summary.md").write_text(summary)
    print(summary)
    if args.metrics:
        args.metrics.parent.mkdir(parents=True, exist_ok=True)
        args.metrics.write_text(json.dumps(metrics(scores), indent=2) + "\n")
    print(f"results in {folder}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
