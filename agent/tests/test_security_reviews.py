"""The hosted worker consumes security jobs without a real token, repo or model."""

import hashlib
import json
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from bridgewatch_agent import hosted, security_patch, security_reviews


def sign(job):
    data = {k: job[k] for k in security_reviews.FIELDS}
    job["id"] = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setenv("BRIDGEWATCH_SECURITY_DRAFTS", "1")
    outbox = tmp_path / "outbox"
    (outbox / "security").mkdir(parents=True)
    (tmp_path / "sources.json").write_text(
        json.dumps({"sources": [{"integration": "requests", "packages": [{"ecosystem": "pypi", "name": "requests"}]}]})
    )
    (tmp_path / "subscribers.json").write_text(
        json.dumps({"subscribers": [{"repository": "org/demo", "delivery": "hosted", "integrations": ["requests"]}]})
    )
    job = {
        "repository": "org/demo",
        "commit": "a" * 40,
        "paths": ["requirements.txt"],
        "advisories": ["CVE-2026-9999"],
        "old": "1.2.0",
        "target": "1.3.0",
        "ecosystem": "PyPI",
        "integration": "requests",
        "package": "requests",
    }

    def clone(repo, token, root):
        root.mkdir()
        (root / "requirements.txt").write_text("Requests==1.2.0  # keep\n")
        (root / "demo.py").write_text("import requests\n")
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)
        return "a" * 40

    def request(method, url, json_body=None, params=None, missing_ok=False):
        assert method in ("GET", "POST")
        if url.endswith("/pulls"):
            if method == "GET":
                return []
            assert json_body["draft"] is True
            return {"html_url": "https://github.com/org/demo/pull/8"}
        if url.endswith("/demo"):
            return {"default_branch": "main", "visibility": "private", "private": True}
        if url.endswith("/heads/main"):
            return {"object": {"sha": "a" * 40}}
        if missing_ok:
            return None
        if method == "GET":
            return {"tree": {"sha": "t"}}
        if url.endswith("/trees"):
            assert json_body["tree"][0]["content"] == "Requests==" + job["target"] + "  # keep\n"
        return {"sha": "f" * 40}

    github = Mock()
    github.request.side_effect = request
    flash = Mock()
    monkeypatch.setattr(security_reviews, "flash_review", flash)
    monkeypatch.setattr(security_patch, "_run", lambda *args: "requests==" + job["target"])
    monkeypatch.setattr(
        httpx,
        "post",
        lambda *args, **kwargs: httpx.Response(
            200, request=httpx.Request("POST", "https://example.org"), json={"results": [{}]}
        ),
    )
    tokens = Mock(return_value="fixture")

    def run(age=0, **kwargs):
        sign(job)
        (outbox / "security/queue.json").write_text(
            json.dumps({"jobs": [job], "checked_at": datetime.now(UTC).isoformat()})
        )
        return hosted.process_outbox(
            outbox, tokens, issues_for=lambda token: github, cloner=clone, now=lambda: time.time() + age, **kwargs
        )

    return job, run, flash, github, tokens


def test_pin_only_draft_and_dedup(work):
    job, run, flash, github, _ = work
    (result,) = run()
    assert result.outcome == "reported"
    assert json.loads(result.path.read_text()) == {"status": "pr", "url": "https://github.com/org/demo/pull/8"}
    job["commit"] = "b" * 40
    assert not run()
    flash.assert_not_called()
    assert sum(c.args[0] == "POST" and c.args[1].endswith("/pulls") for c in github.request.call_args_list) == 1


def test_complex_upgrade_single_attempt_even_if_model_fails(work):
    job, run, flash, github, _ = work
    job["target"] = "2.0.0"
    flash.side_effect = RuntimeError("busy")
    (result,) = run()
    assert json.loads(result.path.read_text())["status"] == "review"
    assert not run()
    flash.assert_called_once()
    assert all(c.args[0] == "GET" for c in github.request.call_args_list)


def test_invalid_stale_skipped_or_disabled_jobs_cost_nothing(work, monkeypatch):
    job, run, flash, _, tokens = work
    assert not run(age=901)
    assert not run(onboarding_only=True)
    assert not run(report=False)
    assert not run(limit=0)
    assert not run(repository="other/repo")
    job["package"] = "unsupported"
    assert not run()
    job["package"] = "requests"
    monkeypatch.delenv("BRIDGEWATCH_SECURITY_DRAFTS")
    assert not run()
    tokens.assert_not_called()
    flash.assert_not_called()


def test_changed_head_aborts_before_resolution(work):
    job, run, flash, _, _ = work
    job["commit"] = "b" * 40
    assert not run()
    flash.assert_not_called()


def test_open_upgrade_checked_before_model(work):
    job, run, flash, github, _ = work
    job["target"] = "2.0.0"
    github.request.side_effect = [
        [
            {
                "number": 4,
                "head": {"ref": "bridgewatch/requests"},
                "title": "Upgrade requests",
                "html_url": "https://github.com/org/demo/pull/4",
            }
        ],
        [{"filename": "requirements.txt", "patch": "+requests==2.0.0"}],
    ]
    (result,) = run()
    assert json.loads(result.path.read_text())["url"].endswith("/4")
    flash.assert_not_called()


@pytest.mark.parametrize(
    "text",
    [
        "requests>=1.2.0",
        "requests==1.2.0\nrequests==1.2.0",
        "other==1.2.0",
        "requests==1.2.0\n--extra-index-url https://example.org",
    ],
)
def test_uncertain_or_non_registry_inputs_are_held(work, text):
    with pytest.raises(ValueError):
        security_patch.replace_pin(Path("requirements.txt"), text, work[0])


def test_refresh_npm_lock_in_isolation(tmp_path, monkeypatch):
    path = tmp_path / "package.json"
    lock = tmp_path / "package-lock.json"
    job = {"ecosystem": "npm", "package": "openai", "old": "1.2.0", "target": "1.2.1"}
    manifest = '{"scripts":{"preinstall":"exit 1"},"dependencies":{"openai":"1.2.0"}}'
    changed = security_patch.replace_pin(path, manifest, job)

    def locktext(v):
        return json.dumps(
            {
                "lockfileVersion": 3,
                "packages": {"node_modules/openai": {"version": v, "resolved": "https://registry.npmjs.org/openai"}},
            }
        )

    lock.write_text(locktext(job["old"]))
    work = tmp_path / "isolated"
    work.mkdir()

    def npm(directory, *args):
        assert "--ignore-scripts" in args
        assert "scripts" not in json.loads((directory / path.name).read_text())
        (directory / lock.name).write_text(locktext(job["target"]))

    monkeypatch.setattr(security_patch, "_run", npm)
    generated, changed_versions = security_patch.resolve(work, path, changed, lock, job, {"openai"})
    assert changed_versions == {("openai", "1.2.1")}
    assert generated == locktext("1.2.1")
    assert lock.read_text() == locktext("1.2.0")


def test_flash_review_bounded_single_call_and_validated_edit(tmp_path, monkeypatch):
    from google import genai

    from bridgewatch_agent.edits import ProposedChanges

    (tmp_path / "demo.py").write_text("import requests\nrequests.old()\n")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)
    factory = Mock()
    client = factory.return_value
    client.__enter__ = Mock(return_value=client)
    client.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(genai, "Client", factory)
    monkeypatch.setenv("BRIDGEWATCH_AGENT_MODEL", "gemini-3.5-flash")
    call = client.models.generate_content
    call.return_value.text = json.dumps(
        {"compatible": True, "edits": [{"path": "demo.py", "before": "requests.old()", "after": "requests.new()"}]}
    )
    changes = ProposedChanges()
    security_reviews.flash_review(
        {"package": "requests", "ecosystem": "PyPI", "old": "1.0", "target": "2.0"}, tmp_path, changes
    )
    assert "requests.new()" in changes.files["demo.py"]
    call.assert_called_once()
    assert call.call_args.kwargs["model"] == "gemini-3.5-flash"
    assert call.call_args.kwargs["config"].max_output_tokens == 1536
    assert factory.call_args.kwargs["http_options"].retry_options.attempts == 1


def test_bad_candidate_or_failed_resolution_never_publishes(work, monkeypatch):
    _, run, flash, github, _ = work
    monkeypatch.setattr(security_patch, "clean_versions", Mock(side_effect=ValueError("new finding")))
    (result,) = run()
    assert json.loads(result.path.read_text())["status"] == "review"
    assert all(c.args[0] == "GET" for c in github.request.call_args_list)
    flash.assert_not_called()


def test_pending_regular_work_defers_duplicate(work, tmp_path):
    job, _, _, _, _ = work
    path = tmp_path / "outbox" / "release.json"
    path.write_text(json.dumps({"repository": job["repository"], "envelope": {"event": {"integration": "requests"}}}))
    assert security_reviews.pending(path.parent, job)
