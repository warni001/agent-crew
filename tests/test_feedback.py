"""Feedback: the stalled-issue payload and the settlement helpers.

Contract under test (see docs/crew-instructions.md, "Module contract")::

    crew.feedback.stalled_issue_payload(task_id, summary, reason="cap") -> dict

The crew never blocks waiting for a human. When a task stalls it
posts a "stalled" issue: title names the task and says stalled, body
carries the summary and the reason. The payload shape is the contract
— the posting itself goes through the mocked ``gh`` CLI, never the
live API.

A finished task settles on its own issue instead: the full done
note goes as the final comment and the issue closes, so there is no
done payload to pin. DEFAULT_TASK keeps one marker: its done note
as a comment on #1, checked by ``default_task_done``.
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


def test_stalled_payload_no_review_reason(feedback_mod):
    payload = feedback_mod.stalled_issue_payload(
        "Fix X", "merged nothing", reason="no_review"
    )
    assert "not done" in payload["body"]
    assert "No fresh matching review was recorded" in payload["body"]
    assert "round/reset cap" not in payload["body"]


def test_stalled_payload_defaults_to_cap(feedback_mod):
    payload = feedback_mod.stalled_issue_payload("Fix X", "hit the cap")
    assert "not done" in payload["body"]
    assert "narrower scope" in payload["body"]
    # No stale advice: there is no round cap to raise (max_rounds is
    # unused under sequential orchestration), so the message must not
    # name one or advise increasing it.
    assert "round/reset cap" not in payload["body"]
    assert "CREW_MAX_ROUNDS" not in payload["body"]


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
    # Label create attempted; the edit is skipped after its failure.
    assert any("label" in argv for argv in calls)
    assert not any("edit" in argv for argv in calls)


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
    # Label create and edit both attempted, no raise.
    assert any("label" in argv for argv in calls)
    assert any("edit" in argv for argv in calls)


@pytest.fixture
def report_issues(feedback_mod, monkeypatch):
    """Keep issue state across mocked GitHub commands."""
    monkeypatch.setenv("CREW_GITHUB_USER_ID", "1")
    issues = []

    def run(argv, **kwargs):
        if argv[1:3] == ["api", "user"]:
            # The crew-id fallback: the token authenticates as user 1.
            return CompletedProcess(argv, 0, "1", "")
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


@pytest.mark.parametrize("issue_number", [None, 84])
def test_repeated_settlement_comments(feedback_mod, report_issues, issue_number):
    repo = "warni001/agent-crew"
    task = "Fix X\n\n" + "x" * 300
    first_url = feedback_mod.report_stalled(repo, task, "First summary", issue_number=issue_number)
    later_task = task if issue_number is None else "Edited task title and body"
    assert feedback_mod.report_stalled(repo, later_task, "Second summary", issue_number=issue_number) == first_url
    [issue] = report_issues
    assert issue["state"] == "open"
    [comment] = issue["comments"]
    assert "Second summary" in comment


def test_capped_legacy_titles_cannot_identify_task(feedback_mod, report_issues):
    repo = "warni001/agent-crew"
    cap = feedback_mod.GITHUB_TITLE_MAX_LENGTH
    task = "x" * cap
    longer_task = task + "\n\nMore work"
    legacy = feedback_mod.stalled_issue_payload(longer_task, "Earlier report")
    shorter = feedback_mod.stalled_issue_payload(task, "Unused summary")
    assert len(legacy["title"]) == cap and legacy["title"] == shorter["title"]
    feedback_mod.open_issue(repo, legacy["title"], legacy["body"])

    url = feedback_mod.report_stalled(repo, task, "Finished", issue_number=84)

    legacy_stalled, fresh = report_issues
    assert legacy_stalled["state"] == "open"
    assert legacy_stalled["comments"] == []
    assert fresh["html_url"] == url
    assert fresh["body"].startswith("<!-- crew-settlement: issue:84 -->\n\n")


def test_other_authors_are_not_reused_or_closed(feedback_mod, report_issues):
    repo = "warni001/agent-crew"
    task = "Fix X"
    payload = feedback_mod.stalled_issue_payload(task, "Earlier report")
    body = f"<!-- crew-settlement: issue:84 -->\n\n{payload['body']}"
    feedback_mod.open_issue(repo, payload["title"], body)
    report_issues[-1]["user"] = {"id": 2}

    url = feedback_mod.report_stalled(repo, task, "Finished", issue_number=84)

    foreign_stalled, fresh = report_issues
    assert foreign_stalled["state"] == "open"
    assert foreign_stalled["comments"] == []
    assert fresh["html_url"] == url
    assert fresh["user"] == {"id": 1}
    assert "Finished" in fresh["body"]


@pytest.mark.parametrize("crew_id", [None, "0", "1_0", "not an ID"])
def test_unconfigured_author_posts_fresh(feedback_mod, report_issues, monkeypatch, crew_id):
    repo = "warni001/agent-crew"
    # Identity truly unknowable: the token lookup also fails, so no
    # author check can match and every settlement posts fresh.
    monkeypatch.setattr(feedback_mod, "_authenticated_user_id", lambda: 0)
    first = feedback_mod.report_stalled(repo, "Fix X", "First report")
    if crew_id is None:
        monkeypatch.delenv("CREW_GITHUB_USER_ID")
    else:
        monkeypatch.setenv("CREW_GITHUB_USER_ID", crew_id)
    assert feedback_mod.report_stalled(repo, "Fix X", "Second report") != first
    assert report_issues[0]["comments"] == []
    assert report_issues[0]["state"] == "open"


@pytest.mark.parametrize("author", [None, {}, {"id": True}, {"id": "1"}, {"id": 1.0}])
def test_unverified_author_metadata_posts_fresh(feedback_mod, report_issues, author):
    repo = "warni001/agent-crew"
    first = feedback_mod.report_stalled(repo, "Fix X", "First report")
    report_issues[0]["user"] = author
    assert feedback_mod.report_stalled(repo, "Fix X", "Second report") != first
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
        feedback_mod.report_stalled("warni001/agent-crew", "Fix X", "Finished")
    # The lookup failure stops the flow: only the api lookup ran.
    assert set(calls) == {"api"}


# --- DEFAULT_TASK marker on #1 ---


@pytest.fixture
def issue_one_comments(feedback_mod, monkeypatch):
    """Fake the #1 comments read for default_task_done."""
    comments = {"pages": [[]]}
    monkeypatch.setenv("CREW_GITHUB_USER_ID", "1")

    def issue_api(repo, path, *args, paginate=False):
        assert path == "/1/comments?per_page=100" and paginate
        return comments["pages"]

    monkeypatch.setattr(feedback_mod, "_issue_api", issue_api)
    return comments


def test_default_task_done_marker(feedback_mod, issue_one_comments):
    marker = feedback_mod.DEFAULT_TASK_MARKER
    pages = issue_one_comments["pages"]
    assert not feedback_mod.default_task_done("warni001/agent-crew")
    pages[0].append({"user": {"id": 2}, "body": f"{marker}\n\nDone"})
    assert not feedback_mod.default_task_done("warni001/agent-crew")
    pages[0].append({"user": {"id": 1}, "body": "Some other note"})
    assert not feedback_mod.default_task_done("warni001/agent-crew")
    pages[0].append({"user": {"id": 1}, "body": f"Prefix\n{marker}\n\nDone"})
    assert not feedback_mod.default_task_done("warni001/agent-crew")
    pages[0].append({"user": {"id": 1}, "body": f"{marker}\n\nDone"})
    assert feedback_mod.default_task_done("warni001/agent-crew")


def test_default_task_done_unknown_identity_raises(feedback_mod, issue_one_comments, monkeypatch):
    monkeypatch.delenv("CREW_GITHUB_USER_ID")
    monkeypatch.setattr(feedback_mod, "_authenticated_user_id", lambda: 0)
    with pytest.raises(RuntimeError, match="cannot verify the crew account"):
        feedback_mod.default_task_done("warni001/agent-crew")


def test_default_task_done_lookup_failure_raises(feedback_mod, monkeypatch):
    monkeypatch.setenv("CREW_GITHUB_USER_ID", "1")
    monkeypatch.setattr(
        feedback_mod, "_issue_api", Mock(side_effect=RuntimeError("gh down"))
    )
    with pytest.raises(RuntimeError, match="gh down"):
        feedback_mod.default_task_done("warni001/agent-crew")


def test_post_default_task_done_posts_marker_first_line(feedback_mod, monkeypatch):
    posted = Mock(return_value="https://example/issues/1#issuecomment-9")
    monkeypatch.setattr(feedback_mod, "comment_on_task_issue", posted)
    url = feedback_mod.post_default_task_done(
        "warni001/agent-crew", "Run summary\n\nPR: https://example/1"
    )
    assert url == "https://example/issues/1#issuecomment-9"
    posted.assert_called_once()
    repo, number, body = posted.call_args.args
    assert (repo, number) == ("warni001/agent-crew", 1)
    assert body.split("\n", 1)[0] == feedback_mod.DEFAULT_TASK_MARKER
    assert "Run summary" in body


# --- settled-note marker for done-note retries (issue #450) ---


def test_task_generation_is_the_task_text_digest(feedback_mod):
    assert feedback_mod.task_generation("Do the thing\n\n") != feedback_mod.task_generation(
        "Do the other thing\n\n"
    )
    assert feedback_mod.task_generation("Do the thing\n\n") == feedback_mod.task_generation(
        "Do the thing\n\n"
    )


def test_settlement_note_posted_matches_pr_and_head(feedback_mod, monkeypatch):
    marker = feedback_mod.settled_note_marker(7, "a" * 40)
    assert marker == "<!-- crew-settled: pr=7 head=" + "a" * 40 + " -->"
    pages = {"pages": [[
        {"body": "Some other note"},
        {"body": f"Run summary\n\nPR: https://example/pull/7\nHead SHA: `{'b' * 40}`"},
        {"body": f"{marker}\n\nRun summary"},
    ]]}
    seen = []

    def issue_api(repo, path, *args, paginate=False):
        seen.append((repo, path, paginate))
        return pages["pages"]

    monkeypatch.setattr(feedback_mod, "_issue_api", issue_api)
    assert feedback_mod.settlement_note_posted("warni001/agent-crew", 42, 7, "a" * 40)
    assert not feedback_mod.settlement_note_posted("warni001/agent-crew", 42, 7, "b" * 40)
    assert not feedback_mod.settlement_note_posted("warni001/agent-crew", 42, 8, "a" * 40)
    assert seen == [
        ("warni001/agent-crew", "/42/comments?per_page=100", True),
    ] * 3


def test_settlement_note_posted_rejects_bad_identity(feedback_mod):
    with pytest.raises(ValueError, match="positive integer"):
        feedback_mod.settlement_note_posted("warni001/agent-crew", 0, 7, "a" * 40)
    with pytest.raises(ValueError, match="PR number and head SHA"):
        feedback_mod.settlement_note_posted("warni001/agent-crew", 42, 0, "a" * 40)
    with pytest.raises(ValueError, match="PR number and head SHA"):
        feedback_mod.settlement_note_posted("warni001/agent-crew", 42, 7, "not-a-sha")


def test_crew_user_id_falls_back_to_token_account(feedback_mod, monkeypatch):
    monkeypatch.delenv("CREW_GITHUB_USER_ID", raising=False)
    monkeypatch.setattr(feedback_mod, "_run", lambda *a, **k: "76012479")
    assert feedback_mod._crew_user_id() == 76012479


def test_crew_user_id_configured_value_wins(feedback_mod, monkeypatch):
    monkeypatch.setenv("CREW_GITHUB_USER_ID", "5")
    monkeypatch.setattr(
        feedback_mod, "_run", Mock(side_effect=AssertionError("must not call gh"))
    )
    assert feedback_mod._crew_user_id() == 5


def test_close_task_issue_without_comment_omits_flag(feedback_mod, monkeypatch):
    calls = []
    _ok_proc(monkeypatch, feedback_mod, calls)
    feedback_mod.close_task_issue("warni001/agent-crew", 42)
    assert calls == [
        ["gh", "issue", "close", "42", "--repo", "warni001/agent-crew"]
    ]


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
    assert {"patch", "remove label"} <= set(writes)
    assert issue["state"] == "open"
    assert {"crew-task", "bug"} == {label["name"] for label in issue["labels"]}
    assert issue["body"] == (
        f"## Re-queue notes\n\n- Verdict: CHANGES_REQUESTED\n- Reviewed at: {timestamp}\n"
        f"- PR: https://github.com/{repo}/pull/7\n- Head SHA: `{head}`\n\n{notes}\n\n{original}"
    )


def test_stalled_payload_loop_and_builder_failed_reasons(feedback_mod):
    """The part 2 stall reasons carry their own explanations: a loop
    stall names the repeating pattern and says the run was going
    around the loop instead of burning to the caps; a builder-failed
    stall says the builder could not deliver a verified PR after
    the maximum 3 attempts. Neither falls through to the generic
    round/reset-cap message."""
    loop = feedback_mod.stalled_issue_payload(
        "Fix X", "Loop detected: the same failure repeated.",
        reason="task_loop_detected",
    )
    assert "going around the loop" in loop["body"]
    assert "not done" in loop["body"]
    assert "round/reset cap" not in loop["body"]
    failed = feedback_mod.stalled_issue_payload(
        "Fix X", "Builder could not deliver a verified PR.",
        reason="builder_failed",
    )
    assert "maximum 3 attempts" in failed["body"]
    assert "not done" in failed["body"]
    assert "round/reset cap" not in failed["body"]
