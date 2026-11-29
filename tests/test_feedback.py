"""Feedback "done" issue payload shape.

Contract under test (see docs/crew-instructions.md, "Module contract")::

    crew.feedback.done_issue_payload(task_id, summary, pr_url=None) -> dict

The crew never blocks waiting for a human. When a task finishes it
posts a "done" issue to GitHub: title names the task and says done,
body carries the summary (and PR link when there is one), labels
include ``"done"``. The payload shape is the contract — the posting
itself goes through the mocked ``gh`` CLI, never the live API.

Blocked until ``crew/feedback.py`` is merged; these tests skip until then.
"""

from __future__ import annotations

import json
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from conftest import require_crew


@pytest.fixture
def feedback_mod():
    return require_crew("feedback")


def test_payload_has_required_keys(feedback_mod):
    payload = feedback_mod.done_issue_payload("crew-v1", "Scaffold merged.")
    assert set(payload) >= {"title", "body", "labels"}


def test_title_names_task_and_done(feedback_mod):
    payload = feedback_mod.done_issue_payload("crew-v1", "Scaffold merged.")
    assert "crew-v1" in payload["title"]
    assert "done" in payload["title"].lower()


def test_body_carries_summary(feedback_mod):
    payload = feedback_mod.done_issue_payload("crew-v1", "Scaffold merged, tests green.")
    assert "Scaffold merged, tests green." in payload["body"]


def test_labels_include_done(feedback_mod):
    payload = feedback_mod.done_issue_payload("crew-v1", "Done.")
    assert "done" in [str(label).lower() for label in payload["labels"]]


def test_pr_url_included_in_body_when_given(feedback_mod):
    payload = feedback_mod.done_issue_payload(
        "crew-v1", "Done.", pr_url="https://github.com/warni001/agent-crew/pull/1"
    )
    assert "https://github.com/warni001/agent-crew/pull/1" in payload["body"]


def test_pr_url_absent_when_not_given(feedback_mod):
    payload = feedback_mod.done_issue_payload("crew-v1", "Done.")
    assert "http" not in payload["body"]


def test_empty_summary_rejected(feedback_mod):
    with pytest.raises(ValueError):
        feedback_mod.done_issue_payload("crew-v1", "")


def test_empty_task_id_rejected(feedback_mod):
    with pytest.raises(ValueError):
        feedback_mod.done_issue_payload("", "Done.")


def test_stalled_payload_review_reason(feedback_mod):
    payload = feedback_mod.stalled_issue_payload(
        "Fix X", "Reviewer requested changes:\nPR #7: fix the test",
        reason="review",
    )
    assert payload["title"] == "[crew] Stalled: Fix X"
    assert "not done" in payload["body"]
    assert "requested changes" in payload["body"]
    assert "round/reset cap" not in payload["body"]


def test_long_task_title_truncated_to_github_cap(feedback_mod):
    """A title built from a long task fits GitHub's 256-char cap;
    a short title is unchanged (see test_stalled_payload_review_reason)."""
    long_task = "Merge the approved open PRs\n\n" + "x" * 500
    payload = feedback_mod.stalled_issue_payload(long_task, "hit the cap")
    assert len(payload["title"]) == 256
    assert payload["title"].startswith("[crew] Stalled: Merge the approved")
    done = feedback_mod.done_issue_payload(long_task, "finished")
    assert len(done["title"]) == 256
    assert done["title"].startswith("[crew] Done: Merge the approved")


def test_stalled_payload_no_review_reason(feedback_mod):
    payload = feedback_mod.stalled_issue_payload(
        "Fix X", "merged nothing", reason="no_review"
    )
    assert "not done" in payload["body"]
    assert "No fresh matching review was recorded" in payload["body"]
    assert "round/reset cap" not in payload["body"]


def test_stalled_payload_defaults_to_cap(feedback_mod):
    payload = feedback_mod.stalled_issue_payload("Fix X", "hit the cap")
    assert "round/reset cap" in payload["body"]


# --- stall marking on the original issue (comment + stalled label) ---


def _ok_proc(monkeypatch, feedback_mod, calls):
    """Mock subprocess.run: record argv, succeed with empty output."""
    from unittest import mock

    def fake_run(argv, **kwargs):
        calls.append(argv)
        return mock.Mock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(feedback_mod.subprocess, "run", fake_run)


def test_comment_on_task_issue_posts_via_gh(feedback_mod, monkeypatch):
    calls = []
    _ok_proc(monkeypatch, feedback_mod, calls)
    url = feedback_mod.comment_on_task_issue(
        "warni001/agent-crew", 42, "Stalled: no_review\n\nnothing shipped"
    )
    assert url == ""
    assert calls == [
        ["gh", "issue", "comment", "42", "--body",
         "Stalled: no_review\n\nnothing shipped",
         "--repo", "warni001/agent-crew"]
    ]


def test_comment_on_task_issue_rejects_other_repos(feedback_mod):
    with pytest.raises(ValueError):
        feedback_mod.comment_on_task_issue("someone-else/other-repo", 1, "x")


def test_close_task_issue_posts_comment_via_gh(feedback_mod, monkeypatch):
    calls = []
    _ok_proc(monkeypatch, feedback_mod, calls)
    feedback_mod.close_task_issue(
        "warni001/agent-crew", 42, "Stalled: no_review\n\nnothing shipped"
    )
    assert calls == [
        ["gh", "issue", "close", "42", "--comment",
         "Stalled: no_review\n\nnothing shipped", "--repo", "warni001/agent-crew"]
    ]


@pytest.mark.parametrize("repo, number", [
    ("someone-else/other-repo", 42),
    ("warni001/agent-crew", "https://github.com/someone-else/other-repo/issues/42"),
    ("warni001/agent-crew", 0),
])
def test_close_task_issue_rejects_out_of_scope_target(feedback_mod, monkeypatch, repo, number):
    calls = []
    _ok_proc(monkeypatch, feedback_mod, calls)
    with pytest.raises(ValueError):
        feedback_mod.close_task_issue(repo, number, "Done")
    assert not calls


def test_ensure_label_creates_with_force(feedback_mod, monkeypatch):
    calls = []
    _ok_proc(monkeypatch, feedback_mod, calls)
    feedback_mod.ensure_label(
        "warni001/agent-crew", "stalled", "Task stalled", "d73a4a"
    )
    assert calls == [
        ["gh", "label", "create", "stalled", "--description", "Task stalled",
         "--color", "d73a4a", "--force", "--repo", "warni001/agent-crew"]
    ]


def test_ensure_label_rejects_other_repos(feedback_mod):
    with pytest.raises(ValueError):
        feedback_mod.ensure_label("someone-else/other-repo", "x", "y", "z")


def test_tag_task_stalled_ensures_label_then_adds_it(feedback_mod, monkeypatch):
    calls = []
    _ok_proc(monkeypatch, feedback_mod, calls)
    feedback_mod.tag_task_stalled("warni001/agent-crew", 42)
    assert calls == [
        ["gh", "label", "create", "stalled", "--description",
         feedback_mod.STALLED_LABEL_DESCRIPTION,
         "--color", "d73a4a", "--force", "--repo", "warni001/agent-crew"],
        ["gh", "issue", "edit", "42", "--add-label", "stalled",
         "--repo", "warni001/agent-crew"],
    ]


def test_tag_task_stalled_tolerates_label_failure(feedback_mod, monkeypatch):
    from unittest import mock

    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if "label" in argv:
            return mock.Mock(returncode=1, stdout="", stderr="boom")
        return mock.Mock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(feedback_mod.subprocess, "run", fake_run)
    # No raise: a labeling failure must never fail settlement.
    feedback_mod.tag_task_stalled("warni001/agent-crew", 42)
    assert len(calls) == 1  # label create only; the edit is skipped


def test_tag_task_stalled_tolerates_edit_failure(feedback_mod, monkeypatch):
    from unittest import mock

    calls = []

    def fake_run(argv, **kwargs):
        calls.append(argv)
        if "edit" in argv:
            return mock.Mock(returncode=1, stdout="", stderr="boom")
        return mock.Mock(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(feedback_mod.subprocess, "run", fake_run)
    feedback_mod.tag_task_stalled("warni001/agent-crew", 42)
    assert len(calls) == 2  # label create + edit attempted, no raise


@pytest.fixture
def report_issues(feedback_mod, monkeypatch):
    """Keep issue state across mocked GitHub commands."""
    monkeypatch.setenv("CREW_GITHUB_USER_ID", "1")
    issues = []

    def run(argv, **kwargs):
        if argv[1] == "api":
            assert "--paginate" in argv and "--slurp" in argv
            assert argv[-1] == "repos/warni001/agent-crew/issues?state=open&per_page=100"
            output = json.dumps([[row] for row in issues if row["state"] == "open"])
        elif argv[1:3] == ["issue", "create"]:
            number = len(issues) + 1
            output = f"https://github.com/warni001/agent-crew/issues/{number}"
            issues.append({
                "number": number, "html_url": output, "labels": [], "state": "open",
                "user": {"id": 1},
                "title": argv[argv.index("--title") + 1],
                "body": argv[argv.index("--body") + 1], "comments": [],
            })
        else:
            assert argv[1:3] in (["issue", "comment"], ["issue", "close"])
            row = issues[int(argv[3]) - 1]
            row["comments"].append(argv[argv.index(
                "--comment" if argv[2] == "close" else "--body"
            ) + 1])
            if argv[2] == "close":
                assert any(
                    other is not row and other["state"] == "open"
                    and other["html_url"] in row["comments"][-1]
                    for other in issues
                )
                row["state"] = "closed"
            output = row["html_url"]
        return CompletedProcess(argv, 0, output, "")

    def popen(argv, **kwargs):
        result = run(argv)
        proc = Mock(returncode=result.returncode)
        proc.communicate.return_value = (result.stdout, result.stderr)
        return proc

    monkeypatch.setattr(feedback_mod.subprocess, "run", run)
    monkeypatch.setattr(feedback_mod.subprocess, "Popen", popen)
    return issues


@pytest.mark.parametrize("outcome", ["done", "stalled"])
@pytest.mark.parametrize("issue_number", [None, 84])
def test_repeated_settlement_comments(feedback_mod, report_issues, outcome, issue_number):
    report = getattr(feedback_mod, f"report_{outcome}")
    repo = "warni001/agent-crew"
    task = "Fix X\n\n" + "x" * 300
    first_url = report(repo, task, "First summary", issue_number=issue_number)
    later_task = task if issue_number is None else "Edited task title and body"
    assert report(repo, later_task, "Second summary", issue_number=issue_number) == first_url
    [issue] = report_issues
    assert issue["state"] == "open"
    [comment] = issue["comments"]
    assert "Second summary" in comment


def test_done_supersedes_legacy_stall(feedback_mod, report_issues):
    repo = "warni001/agent-crew"
    task = "Fix X"
    other = feedback_mod.stalled_issue_payload(task + "\n\nOther work", "Unrelated stall")
    legacy = feedback_mod.stalled_issue_payload(task, "Previous stall")
    feedback_mod.open_issue(repo, other["title"], other["body"])
    feedback_mod.open_issue(repo, legacy["title"], legacy["body"])

    done_url = feedback_mod.report_done(repo, task, "Finished", issue_number=84)

    unrelated, stalled, done = report_issues
    assert unrelated["state"] == "open"
    assert stalled["state"] == "closed"
    assert stalled["comments"] == [f"Superseded by {done_url}"]
    assert done["state"] == "open"
    assert done["title"].startswith(feedback_mod.DONE_TITLE_PREFIX)


def test_capped_legacy_titles_cannot_identify_task(feedback_mod, report_issues):
    repo = "warni001/agent-crew"
    cap = feedback_mod.GITHUB_TITLE_MAX_LENGTH
    task = "x" * (cap - len(feedback_mod.DONE_TITLE_PREFIX))
    longer_task = task + "\n\nMore work"
    for make_payload in (feedback_mod.done_issue_payload, feedback_mod.stalled_issue_payload):
        legacy = make_payload(longer_task, "Earlier report")
        shorter = make_payload(task, "Unused summary")
        assert len(legacy["title"]) == cap and legacy["title"] == shorter["title"]
        feedback_mod.open_issue(repo, legacy["title"], legacy["body"])

    url = feedback_mod.report_done(repo, task, "Finished", issue_number=84)

    legacy_done, legacy_stalled, fresh = report_issues
    for issue in (legacy_done, legacy_stalled):
        assert issue["state"] == "open"
        assert issue["comments"] == []
    assert fresh["html_url"] == url
    assert fresh["body"].startswith("<!-- crew-settlement: issue:84 -->\n\n")


@pytest.mark.parametrize("marked_outcome", ["done", "stalled"])
def test_other_authors_are_not_reused_or_closed(feedback_mod, report_issues, marked_outcome):
    repo = "warni001/agent-crew"
    task = "Fix X"
    for outcome in ("done", "stalled"):
        payload = getattr(feedback_mod, f"{outcome}_issue_payload")(task, "Earlier report")
        body = payload["body"]
        if outcome == marked_outcome:
            body = f"<!-- crew-settlement: issue:84 -->\n\n{body}"
        feedback_mod.open_issue(repo, payload["title"], body)
        report_issues[-1]["user"] = {"id": 2}

    url = feedback_mod.report_done(repo, task, "Finished", issue_number=84)

    foreign_done, foreign_stalled, fresh = report_issues
    for report in (foreign_done, foreign_stalled):
        assert report["state"] == "open"
        assert report["comments"] == []
    assert fresh["html_url"] == url
    assert fresh["user"] == {"id": 1}
    assert "Finished" in fresh["body"]


@pytest.mark.parametrize("crew_id", [None, "0", "1_0", "not an ID"])
def test_unconfigured_author_posts_fresh(feedback_mod, report_issues, monkeypatch, crew_id):
    repo = "warni001/agent-crew"
    first = feedback_mod.report_done(repo, "Fix X", "First report")
    if crew_id is None:
        monkeypatch.delenv("CREW_GITHUB_USER_ID")
    else:
        monkeypatch.setenv("CREW_GITHUB_USER_ID", crew_id)
    assert feedback_mod.report_done(repo, "Fix X", "Second report") != first
    assert report_issues[0]["comments"] == []
    assert report_issues[0]["state"] == "open"


@pytest.mark.parametrize("author", [None, {}, {"id": True}, {"id": "1"}, {"id": 1.0}])
def test_unverified_author_metadata_posts_fresh(feedback_mod, report_issues, author):
    repo = "warni001/agent-crew"
    first = feedback_mod.report_done(repo, "Fix X", "First report")
    report_issues[0]["user"] = author
    assert feedback_mod.report_done(repo, "Fix X", "Second report") != first
    assert report_issues[0]["comments"] == []
    assert report_issues[0]["state"] == "open"


def test_lookup_failure_does_not_create_report(feedback_mod, monkeypatch):
    monkeypatch.setenv("CREW_GITHUB_USER_ID", "1")
    calls = []

    def popen(argv, **kwargs):
        calls.append(argv[1])
        proc = Mock(returncode=1)
        proc.communicate.return_value = ("", "lookup failed")
        return proc

    monkeypatch.setattr(feedback_mod.subprocess, "Popen", popen)
    with pytest.raises(RuntimeError, match="lookup failed"):
        feedback_mod.report_done("warni001/agent-crew", "Fix X", "Finished")
    assert calls == ["api"]


def test_requeue_preserves_issue_after_bound_review(feedback_mod, monkeypatch, tmp_path):
    tools = require_crew("tools")
    ledger = require_crew("ledger").Ledger(tmp_path / "ledger.jsonl")
    monkeypatch.setenv("CREW_LEDGER_PATH", str(ledger.path))
    monkeypatch.setenv("GH_TOKEN", "crew-fixture")
    monkeypatch.setenv("REVIEWER_GITHUB_TOKEN", "reviewer-fixture")
    repo, head = tools.ALLOWED_REPO, "a" * 40
    notes, original = "  Fix the test.\n\nKeep this detail.  ", "  Original\r\nbody\n"
    url = f"https://github.com/{repo}/issues/42"
    issue = {"body": original, "state": "closed", "html_url": url,
             "labels": [{"name": label} for label in ("crew-task", "stalled", "bug")]}
    writes = []

    def popen(cmd, *, env, **kwargs):
        assert "REVIEWER_GITHUB_TOKEN" not in env
        if cmd[:3] == ["gh", "pr", "view"]:
            assert env["GH_TOKEN"] == "crew-fixture"
            data = {"headRefOid": head, "headRefName": "crew/task-42", "baseRefOid": "b" * 40,
                    "title": "Fix the test", "body": "",
                    "state": "OPEN", "isCrossRepository": False, "baseRefName": "main"}
        elif cmd[-1] == f"repos/{repo}/compare/{'b' * 40}...{head}":
            assert env["GH_TOKEN"] == "crew-fixture"
            return Mock(returncode=0, communicate=Mock(return_value=(b"diff --git a/test b/test", b"")))
        elif "POST" in cmd:
            assert env["GH_TOKEN"] == "reviewer-fixture"
            assert cmd[6] == f"repos/{repo}/pulls/7/reviews"
            assert "event=REQUEST_CHANGES" in cmd and f"body={notes}" in cmd
            data = {}
        else:
            assert env["GH_TOKEN"] == "crew-fixture"
            assert cmd[:5] == ["gh", "api", "--hostname", "github.com", f"repos/{repo}/issues/42"]
            if "PATCH" in cmd:
                writes.append("patch")
                issue["body"] = next(arg.removeprefix("body=") for arg in cmd if arg.startswith("body="))
                assert "state=open" in cmd
                issue["state"] = "open"
            data = issue
        return Mock(returncode=0, communicate=Mock(return_value=(json.dumps(data), "")))

    def run(cmd, *, env, **kwargs):
        assert env["GH_TOKEN"] == "crew-fixture"
        assert "REVIEWER_GITHUB_TOKEN" not in env
        assert cmd == ["gh", "issue", "edit", "42", "--remove-label", "stalled", "--repo", repo]
        writes.append("remove label")
        issue["labels"].remove({"name": "stalled"})
        return CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(feedback_mod.subprocess, "Popen", popen)
    monkeypatch.setattr(feedback_mod.subprocess, "run", run)
    target = tools.TaskPR("crew/task-42", 7, head)
    with tools.review_task_issue(42, target):
        with pytest.raises(RuntimeError, match="verified task PR and head"):
            tools.record_sign_off(8, "changes_requested", head, notes)
        with pytest.raises(RuntimeError, match="verified task PR and head"):
            tools.record_sign_off(7, "changes_requested", "b" * 40, notes)
        tools.read_pr(repo, 7)
        result = tools.record_sign_off(7, "changes_requested", head, notes)
    [review] = ledger.sign_offs(7)
    timestamp = review["ts"]
    assert result.endswith(timestamp) and review["issue_number"] == 42
    assert not writes
    assert feedback_mod.requeue_task_issue(repo, 42, review) == url
    assert feedback_mod.requeue_task_issue(repo, 42, review) == url
    assert writes == ["patch", "remove label"]
    assert issue["state"] == "open"
    assert issue["labels"] == [{"name": "crew-task"}, {"name": "bug"}]
    assert issue["body"] == (
        f"## Re-queue notes\n\n- Verdict: CHANGES_REQUESTED\n- Reviewed at: {timestamp}\n"
        f"- PR: https://github.com/{repo}/pull/7\n- Head SHA: `{head}`\n\n{notes}\n\n{original}"
    )
