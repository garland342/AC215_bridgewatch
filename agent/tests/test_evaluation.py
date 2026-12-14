"""The evaluation harness: cases, the review it runs, scoring, Docker tests, the summary.

No model and no Docker here: the agent is a fake that proposes edits through
the real propose_edit tool, and ``docker`` is a fake ``run``. The cases'
labels themselves are validated with ``bridgewatch-agent-eval --check-cases
--run-tests`` (real Docker).
"""

import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from bridgewatch_agent import evaluation
from bridgewatch_agent.agent import create_agent
from bridgewatch_agent.config import load_config
from bridgewatch_agent.edits import parse_verdict
from bridgewatch_agent.evaluation import (
    CONFIGURATIONS,
    EVALUATION_ROOT,
    Review,
    check_cases,
    load_case,
    load_cases,
    main,
    metrics,
    review,
    run_case_test,
    score,
    summarize,
)
from bridgewatch_agent.onboarding import build_onboarding_task

CASES = EVALUATION_ROOT / "cases"


def case(case_id):
    return load_case(CASES / case_id)


# -- the cases ----------------------------------------------------------------------


def test_every_case_loads_and_its_reference_fix_passes_the_checks():
    cases = load_cases(CASES)
    assert len(cases) >= 10
    assert {c.decision for c in cases} == {"affected", "not_affected", "blocked"}
    assert check_cases(cases, run_tests=False) == []


def test_a_malformed_case_is_refused(tmp_path):
    folder = tmp_path / "bad"
    (folder / "repo").mkdir(parents=True)
    (folder / "case.json").write_text(json.dumps({
        "description": "x", "package": {"integration": "a", "package": "a", "from": "1", "to": "2", "upstream": "o/a"},
        "expected": {"decision": "affected"},  # affected, but no files to fix
    }))
    with pytest.raises(ValueError, match="lists the files"):
        load_case(folder)
    with pytest.raises(ValueError, match="unknown case"):
        load_cases(CASES, ["no-such-case"])


# -- the review ------------------------------------------------------------------------


def fake_agent(edits, verdict, seen):
    """Proposes ``edits`` with the real propose_edit tool, then reports ``verdict``."""
    async def run(task, workspace, tools=(), retrieval=True):
        seen.update(task=task, tools=[tool.__name__ for tool in tools], retrieval=retrieval)
        propose_edit = next(tool for tool in tools if tool.__name__ == "propose_edit")
        for path, before, after in edits:
            assert propose_edit(path, before, after).get("accepted"), (path, before)
        return f"Report.\n\n**Verdict: {verdict}**", Counter({"read_file": 2, "propose_edit": len(edits)})
    return run


REGEX_FIX = [("app/models.py", 'Field(regex=r"^[A-Za-z0-9-]+$")', 'Field(pattern=r"^[A-Za-z0-9-]+$")'),
             ("app/models.py", 'Field(regex=r"^[A-Za-z0-9_.-]+$")', 'Field(pattern=r"^[A-Za-z0-9_.-]+$")'),
             ("requirements.txt", "pydantic==1.10.13", "pydantic==2.5.0")]


def test_a_correct_review_of_an_affected_case_scores_as_a_correct_fix():
    seen = {}
    result = review(case("pydantic-field-regex"), CONFIGURATIONS["full"], runner=fake_agent(REGEX_FIX, "affected", seen))
    scored = score(case("pydantic-field-regex"), "full", 1, result)

    assert seen["retrieval"] is True
    assert seen["tools"] == [
        "read_package_changelog", "compare_package_versions", "check_package_versions", "propose_edit"]
    assert "check_package_versions" in seen["task"] and "Verdict:" in seen["task"]
    assert scored.verdict == "affected" and scored.decision_correct and scored.pull_request
    assert scored.files_found and scored.checks_passed == scored.checks_total == 2
    assert scored.fix_correct is True and not scored.missed_pr and scored.tool_calls["propose_edit"] == 3


def test_model_only_has_no_upstream_tools_and_no_search():
    seen = {}
    review(case("httpx-plain-get"), CONFIGURATIONS["model-only"], runner=fake_agent([], "not affected", seen))
    assert seen["retrieval"] is False and seen["tools"] == ["propose_edit"]
    assert "No upstream tools are available" in seen["task"] and "compare_package_versions" not in seen["task"]


def test_a_partial_fix_or_a_missing_pr_is_not_a_correct_fix():
    pin_only = review(case("pydantic-field-regex"), CONFIGURATIONS["full"],
                      runner=fake_agent([REGEX_FIX[2]], "affected", {}))
    scored = score(case("pydantic-field-regex"), "full", 1, pin_only)
    # A version bump alone opens no PR (the worker's rule), and regex= is still there.
    assert scored.missed_pr and not scored.pull_request and scored.checks_passed == 1 and scored.fix_correct is False

    one_of_two = review(case("pydantic-field-regex"), CONFIGURATIONS["full"],
                        runner=fake_agent(REGEX_FIX[:1] + REGEX_FIX[2:], "affected", {}))
    assert score(case("pydantic-field-regex"), "full", 1, one_of_two).fix_correct is False


def test_edits_on_an_unaffected_case_count_as_an_unnecessary_pr():
    result = review(case("httpx-plain-get"), CONFIGURATIONS["full"], runner=fake_agent(
        [("app/status.py", "timeout=10.0", "timeout=30.0")], "affected", {}))
    scored = score(case("httpx-plain-get"), "full", 1, result)
    assert scored.unnecessary_pr and not scored.decision_correct and scored.fix_correct is None


def test_a_blocked_case_is_correct_when_the_review_proposes_nothing():
    result = review(case("requests-yanked-release"), CONFIGURATIONS["full"], runner=fake_agent([], "blocked", {}))
    scored = score(case("requests-yanked-release"), "full", 1, result)
    assert scored.decision_correct and not scored.pull_request and not scored.unnecessary_pr


@pytest.mark.parametrize(("report", "verdict"), [
    ("text\nVerdict: affected", "affected"),
    ("text\n**Verdict: Not affected.**", "not_affected"),
    ("Verdict: affected\n...\n> Verdict: `blocked`", "blocked"),
    ("no verdict line", None),
])
def test_the_verdict_is_read_from_the_last_verdict_line(report, verdict):
    assert parse_verdict(report) == verdict


def test_a_failed_agent_run_is_reported_not_scored():
    async def broken(task, workspace, tools=(), retrieval=True):
        raise TimeoutError("model busy")
    with pytest.raises(RuntimeError, match="model busy"):
        review(case("httpx-plain-get"), CONFIGURATIONS["full"], runner=broken)


def test_without_search_the_agent_has_no_documentation_tool(tmp_path):
    names = lambda agent: [getattr(tool, "__name__", getattr(tool, "name", "")) for tool in agent.tools]  # noqa: E731
    config = load_config({"BRIDGEWATCH_WORKSPACE_ROOT": str(tmp_path)})
    assert "search_documentation" in names(create_agent(config))
    assert "search_documentation" not in names(create_agent(config, retrieval=False))


def test_the_production_prompt_keeps_its_upstream_steps():
    task = build_onboarding_task("o/r", [case("pydantic-field-regex").package])
    assert "compare_package_versions" in task and "Verdict:" not in task  # no edits offered, no verdict asked


# -- tests in Docker -----------------------------------------------------------------------


def fake_docker(build=0, test=0, seen=None):
    def run(command, **kwargs):
        if command[1] == "build":
            context = Path(command[-1])
            if seen is not None:
                seen["dockerfile"] = (context / "Dockerfile").read_text()
                seen["test_file"] = (context / "tests" / "test_models.py").read_text()
                seen["models"] = (context / "app" / "models.py").read_text()
            return SimpleNamespace(returncode=build)
        if seen is not None:
            seen["run"] = command
        return SimpleNamespace(returncode=test)
    return run


def test_the_case_test_runs_offline_on_the_edited_repo_with_its_own_tests_restored():
    seen = {}
    files = {"app/models.py": "edited", "tests/test_models.py": "def test_nothing(): pass\n"}  # tries to change the test
    assert run_case_test(case("pydantic-field-regex"), files, run=fake_docker(seen=seen)).status == "passed"
    assert seen["models"] == "edited"
    assert "test_an_invalid_owner_is_rejected" in seen["test_file"]  # the case's own test, not the edited one
    assert "pydantic==2.5.0" in seen["dockerfile"]
    assert seen["run"][:5] == ["docker", "run", "--rm", "--network", "none"]


@pytest.mark.parametrize(("build", "test", "outcome"), [(1, 0, "error"), (0, 1, "failed"), (0, 0, "passed")])
def test_case_test_outcomes(build, test, outcome):
    assert run_case_test(case("pydantic-field-regex"), {}, run=fake_docker(build, test)).status == outcome
    assert run_case_test(case("openai-v1-minor-upgrade"), {}, run=fake_docker(build, test)).status == "skipped"


# -- summary and command ---------------------------------------------------------------------


def test_the_summary_has_a_row_per_configuration_and_per_case():
    good = review(case("pydantic-field-regex"), CONFIGURATIONS["full"], runner=fake_agent(REGEX_FIX, "affected", {}))
    bad = Review("no verdict", Counter(), good.changes.__class__(), 3.0, good.original)
    scores = [score(case("pydantic-field-regex"), "full", 1, good),
              score(case("pydantic-field-regex"), "model-only", 1, bad)]
    text = summarize(scores)
    assert "| full | 1/1 (100%) | 1/1 (100%) | n/a | 0/1 (0%) | 0/1 (0%) |" in text
    assert "| model-only | 0/1 (0%) | 0/1 (0%) | n/a | 1/1 (100%) | 0/1 (0%) |" in text
    assert "(none) ✗" in text


def test_the_command_writes_results_and_a_summary(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluation, "run_agent", fake_agent(REGEX_FIX, "affected", {}))
    code = evaluation.main(["--case", "pydantic-field-regex", "--config", "full", "--out", str(tmp_path)])
    assert code == 0
    (folder,) = tmp_path.iterdir()
    results = json.loads((folder / "results.json").read_text())
    assert results[0]["fix_correct"] is True and results[0]["configuration"] == "full"
    assert "# Bridgewatch evaluation" in (folder / "summary.md").read_text()


def test_check_cases_with_docker_compares_before_and_after(monkeypatch):
    outcomes = iter(["failed", "passed"])  # original fails, reference passes: as it should
    monkeypatch.setattr(evaluation, "run_case_test", lambda c, files, run=None: evaluation.CaseTestRun(next(outcomes)))
    assert check_cases([case("pydantic-field-regex")], run_tests=True) == []
    outcomes = iter(["passed", "passed"])  # the original already passes: the test proves nothing
    assert check_cases([case("pydantic-field-regex")], run_tests=True) == [
        "pydantic-field-regex: test on the original is passed, expected failed"]


# -- several packages, and files that must stay unchanged ------------------------------


def test_a_case_can_review_several_packages_with_their_own_labels():
    mixed = case("mixed-openai-and-pydantic")
    assert [p.package for p in mixed.packages] == ["openai", "pydantic"]
    assert mixed.package_decisions == ("affected", "not_affected") and mixed.decision == "affected"
    assert mixed.unchanged == ("app/schemas.py",)

    seen = {}
    review(mixed, CONFIGURATIONS["full"], runner=fake_agent([], "affected", seen))
    assert "openai" in seen["task"] and "pydantic" in seen["task"]  # one review covers both


def test_package_labels_must_agree_with_the_overall_decision(tmp_path):
    folder = tmp_path / "bad"
    (folder / "repo").mkdir(parents=True)
    package = {"integration": "a", "package": "a", "from": "1", "to": "2", "upstream": "o/a"}
    (folder / "case.json").write_text(json.dumps({
        "description": "x",
        "packages": [{**package, "decision": "not_affected"}, {**package, "decision": "blocked"}],
        "expected": {"decision": "not_affected"},  # blocked wins over not_affected
    }))
    with pytest.raises(ValueError, match="make the review blocked"):
        load_case(folder)


def test_editing_a_file_that_must_stay_unchanged_is_a_collateral_edit():
    mixed = case("mixed-openai-and-pydantic")
    fix = [("app/ai.py", "import openai\n", "from openai import OpenAI\n"),
           ("app/schemas.py", "text: str\n    tokens: int", "text: str\n    tokens: int = 0")]
    scored = score(mixed, "full", 1, review(mixed, CONFIGURATIONS["full"], runner=fake_agent(fix, "affected", {})))
    assert scored.collateral == ["app/schemas.py"] and scored.fix_correct is False
    assert "app/schemas.py ✗" in summarize([scored])


def test_the_docker_test_installs_every_package_under_review():
    seen = {}

    def run(command, **kwargs):
        if command[1] == "build":
            seen["dockerfile"] = (Path(command[-1]) / "Dockerfile").read_text()
        return SimpleNamespace(returncode=0)

    assert run_case_test(case("mixed-openai-and-pydantic"), {}, run=run).status == "passed"
    assert "openai==1.40.0 pydantic==2.9.0" in seen["dockerfile"]


def test_a_failed_test_keeps_its_log_and_the_score_keeps_the_proposed_diff():
    def run(command, **kwargs):
        if command[1] == "build":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="E   AssertionError: tokens\n1 failed", stderr="")
    ran = run_case_test(case("pydantic-field-regex"), {}, run=run)
    assert ran.status == "failed" and "1 failed" in ran.output

    good = review(case("pydantic-field-regex"), CONFIGURATIONS["full"], runner=fake_agent(REGEX_FIX, "affected", {}))
    scored = score(case("pydantic-field-regex"), "full", 1, good, ran.status, ran.output)
    assert scored.test_output.endswith("1 failed")
    assert {d["path"] for d in scored.diff} == set(good.changes.files) and "+++ b/" in scored.diff[0]["patch"]


def test_metrics_are_fractions_per_configuration():
    good = review(case("pydantic-field-regex"), CONFIGURATIONS["full"], runner=fake_agent(REGEX_FIX, "affected", {}))
    numbers = metrics([score(case("pydantic-field-regex"), "full", 1, good)])
    assert numbers["full"]["decision_accuracy"] == 1.0 and numbers["full"]["correct_fixes"] == 1.0
    assert numbers["full"]["tests_passed"] is None  # no test run: unknown, not zero
    assert numbers["full"]["runs"] == 1


def test_unknown_configurations_are_refused(capsys):
    with pytest.raises(SystemExit):
        main(["--configs", "full,nonsense"])
    assert "nonsense" in capsys.readouterr().err
