"""Formal GitHub review and ledger sign-off use the same verdict."""

import json
import os
from unittest.mock import Mock

import pytest

from crew import tools
from crew.ledger import Ledger

HEAD = "a" * 40


@pytest.fixture
def review_env(monkeypatch, tmp_path):
    path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("CREW_LEDGER_PATH", str(path))
    monkeypatch.setenv("REVIEWER_GITHUB_TOKEN", "reviewer-fixture")
    monkeypatch.setenv("GH_TOKEN", "crew-fixture")
    monkeypatch.setenv("GITHUB_TOKEN", "crew-fixture")
    return Ledger(path)


@pytest.mark.parametrize(("verdict", "flag"), [
    ("approved", "APPROVE"),
    ("changes_requested", "REQUEST_CHANGES"),
])
@pytest.mark.parametrize("current", [True, False])
def test_review_posts_then_records_sign_off(monkeypatch, review_env, verdict, flag, current):
    calls = []

    def popen(cmd, *, env, **kwargs):
        calls.append((cmd, env))
        if len(calls) <= 2:
            assert review_env.sign_offs(42) == []
        else:
            assert [entry["verdict"] for entry in review_env.sign_offs(42)] == ["approved"]
        head = HEAD if len(calls) <= 2 or current else "b" * 40
        proc = Mock(returncode=0)
        proc.communicate.return_value = (json.dumps({"headRefOid": head, "state": "OPEN", "isDraft": True}), "")
        return proc

    monkeypatch.setattr(tools.subprocess, "Popen", popen)
    assert "recorded" in tools.record_sign_off(42, verdict, HEAD, "review notes")
    assert [entry["verdict"] for entry in review_env.sign_offs(42)] == [verdict]
    assert review_env.sign_offs(42)[0]["head_sha"] == HEAD
    assert review_env.sign_offs(42)[0]["notes"] == "review notes"
    assert tools.check_review_sign_off(42).startswith("YES" if verdict == "approved" else "NO")
    assert calls[0][1]["GH_TOKEN"] == os.environ["GH_TOKEN"] == "crew-fixture"
    assert "REVIEWER_GITHUB_TOKEN" not in calls[0][1]
    cmd, env = calls[1]
    assert cmd == ["gh", "api", "--hostname", "github.com", "--method", "POST",
                   f"repos/{tools.ALLOWED_REPO}/pulls/42/reviews", "-f", f"commit_id={HEAD}",
                   "-f", f"event={flag}", "-f", "body=review notes"]
    assert env["GH_TOKEN"] == "reviewer-fixture"
    assert "GITHUB_TOKEN" not in env and "REVIEWER_GITHUB_TOKEN" not in env
    if verdict == "approved" and current:
        ready = ["gh", "pr", "ready", "42", "--repo", tools.ALLOWED_REPO]
        ready_cmd, ready_env = next(
            (cmd, env) for cmd, env in calls if cmd[:3] == ["gh", "pr", "ready"]
        )
        assert ready_cmd == ready
        assert ready_env["GH_TOKEN"] == "crew-fixture"
        assert "REVIEWER_GITHUB_TOKEN" not in ready_env
    else:
        # No pr-ready call on any path that is not approved-and-current.
        assert not any(cmd[:3] == ["gh", "pr", "ready"] for cmd, _env in calls)


FOOTER_BODY = (
    "Fix details.\n\nSkipped: live deploy.\nNot checked: Azure validation.\nRisk: none to the live app."
)


@pytest.mark.parametrize(("kwargs", "draft"), [({}, True), ({"draft": False}, False)])
def test_open_pr_draft_default(monkeypatch, kwargs, draft):
    url = f"https://github.com/{tools.ALLOWED_REPO}/pull/42"
    run = Mock(return_value=url)
    monkeypatch.setattr(tools, "_run", run)
    # The gate must pass to reach the draft handling: stub the
    # fingerprint so the recorded proof matches this tree.
    monkeypatch.setattr(tools, "_candidate_tree_fingerprint", lambda: "proof")
    monkeypatch.setattr(tools, "_FULL_SUITE_PROOF", "proof")
    assert tools.open_pr(tools.ALLOWED_REPO, "Title", FOOTER_BODY, "crew/task-42", **kwargs) == url
    cmd = ["gh", "pr", "create", "--repo", tools.ALLOWED_REPO, "--head", "crew/task-42",
           "--base", "main", "--title", "Title", "--body", FOOTER_BODY]
    run.assert_called_once_with(cmd + (["--draft"] if draft else []))


@pytest.mark.parametrize("body", [
    "Body without a footer",
    "Details.\n\nSkipped: live deploy.\nRisk: none.",
    "Details.\n\nRisk: none.",
])
def test_open_pr_refuses_body_without_footer(monkeypatch, body):
    run = Mock()
    monkeypatch.setattr(tools, "_run", run)
    # The gate must pass to reach the footer check: stub the
    # fingerprint so the recorded proof matches this tree.
    monkeypatch.setattr(tools, "_candidate_tree_fingerprint", lambda: "proof")
    monkeypatch.setattr(tools, "_FULL_SUITE_PROOF", "proof")
    with pytest.raises(ValueError, match="skipped/not-checked/risk"):
        tools.open_pr(tools.ALLOWED_REPO, "Title", body, "crew/task-42")
    run.assert_not_called()


def test_missing_review_token_never_falls_back(monkeypatch, review_env, mock_gh):
    monkeypatch.delenv("REVIEWER_GITHUB_TOKEN")
    with pytest.raises(RuntimeError, match="missing REVIEWER_GITHUB_TOKEN"):
        tools.record_sign_off(42, "approved", HEAD)
    assert mock_gh == []
    assert review_env.sign_offs(42) == []


def test_failed_review_does_not_record_or_leak_output(monkeypatch, review_env, caplog):
    monkeypatch.setattr(tools, "_pr_view", lambda *a: {"headRefOid": HEAD})
    proc = Mock(returncode=1)
    proc.communicate.return_value = ("", "error containing reviewer-fixture")
    popen = Mock(return_value=proc)
    monkeypatch.setattr(tools.subprocess, "Popen", popen)
    with pytest.raises(RuntimeError, match="gh api --hostname failed") as exc:
        tools.record_sign_off(42, "approved", HEAD)
    assert "reviewer-fixture" not in str(exc.value) + caplog.text
    assert review_env.sign_offs(42) == []
    popen.assert_called_once()


@pytest.mark.parametrize("verdict", ["approved", "changes_requested"])
def test_workflow_review_requires_a_fresh_successful_diff_read(monkeypatch, review_env, verdict):
    target = tools.TaskPR("crew/task-42", 42, HEAD)
    pr = dict(title="Fix", body="Details", baseRefOid="b" * 40, headRefOid=HEAD,
              state="OPEN", isDraft=False, headRefName=target.branch, baseRefName="main",
              isCrossRepository=False)
    monkeypatch.setattr(tools, "_pr_view", view := Mock(return_value=pr))
    monkeypatch.setattr(tools, "_run", run := Mock(return_value="x" * (tools._READ_MAX_OUTPUT + 1)))

    with tools.review_task_issue(42, target):
        with pytest.raises(RuntimeError, match="complete read_pr"):
            tools.record_sign_off(42, verdict, HEAD)
        with pytest.raises(RuntimeError, match="verified task PR"):
            tools.read_pr(tools.ALLOWED_REPO, 43)
        view.assert_not_called()
        pr["headRefOid"] = "c" * 40
        with pytest.raises(RuntimeError, match="head moved"):
            tools.read_pr(tools.ALLOWED_REPO, 42)
        run.assert_not_called()
        pr["headRefOid"] = HEAD
        with pytest.raises(RuntimeError, match="too large"):
            tools.read_pr(tools.ALLOWED_REPO, 42)
        with pytest.raises(RuntimeError, match="complete read_pr"):
            tools.record_sign_off(42, verdict, HEAD)
        run.assert_called_once()
        assert review_env.sign_offs(42) == []

        run.return_value = "diff --git a/file b/file"
        assert run.return_value in tools.read_pr(tools.ALLOWED_REPO, 42)
        assert run.call_args.args[0][-1] == f"repos/{tools.ALLOWED_REPO}/compare/{'b' * 40}...{HEAD}"
        tools.record_sign_off(42, verdict, HEAD)
        assert f"commit_id={HEAD}" in run.call_args.args[0]

    [entry] = review_env.sign_offs(42)
    assert entry["issue_number"] == 42
    assert entry["verdict"] == verdict
    run.reset_mock()
    with tools.review_task_issue(42, target):
        with pytest.raises(RuntimeError, match="complete read_pr"):
            tools.record_sign_off(42, verdict, HEAD)
    run.assert_not_called()
    assert review_env.sign_offs(42) == [entry]


@pytest.mark.parametrize("finding_id", ["", "Missing-assertion", "a--b", "-a", "a-", "a_b", "a b", "a\n", 42])
def test_malformed_finding_id_is_rejected_before_github(monkeypatch, review_env, finding_id):
    view = Mock()
    run = Mock()
    monkeypatch.setattr(tools, "_pr_view", view)
    monkeypatch.setattr(tools, "_run", run)
    with pytest.raises(ValueError, match="finding_id"):
        tools.record_sign_off(42, "changes_requested", HEAD, finding_id=finding_id)
    view.assert_not_called()
    run.assert_not_called()
    assert review_env.sign_offs(42) == []


def test_finding_id_is_persisted_on_rejection(monkeypatch, review_env):
    monkeypatch.setattr(tools, "_pr_view", view := Mock(return_value={"headRefOid": HEAD}))
    monkeypatch.setattr(tools, "_run", run := Mock())
    with pytest.raises(ValueError, match="finding_id"):
        tools.record_sign_off(42, "approved", HEAD, finding_id="missing-assertion-2")
    view.assert_not_called()
    run.assert_not_called()

    tools.record_sign_off(42, "changes_requested", HEAD, "Add the assertion", finding_id="missing-assertion-2")
    [entry] = review_env.sign_offs(42)
    assert entry["finding_id"] == "missing-assertion-2"
    assert entry["notes"] == "Add the assertion"
    assert "body=Add the assertion" in run.call_args.args[0]


def test_moved_head_refuses_review(monkeypatch, review_env):
    monkeypatch.setattr(tools, "_pr_view", lambda *a: {"headRefOid": "b" * 40})
    run = Mock()
    monkeypatch.setattr(tools, "_run", run)
    with pytest.raises(RuntimeError, match="head moved"):
        tools.record_sign_off(42, "approved", HEAD)
    run.assert_not_called()
    assert review_env.sign_offs() == []
