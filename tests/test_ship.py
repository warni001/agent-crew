"""Ship preflight, watch, and rework use GitHub state, not model claims."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response

BRANCH = "crew/task-7"
HEAD = "a" * 40
NEW = "b" * 40
REPO = tools.ALLOWED_REPO
CONFIG = CrewConfig(deadline_iso="2099-01-01T00:00:00+00:00")
CLEAN = "Pull request is in clean status"


def snapshot(head=HEAD, state="OPEN", *, armed=True):
    return dict(id="PR_node", headRefOid=head, state=state, baseRefName="main",
                isCrossRepository=False, isDraft=False, mergeable="MERGEABLE",
                autoMergeRequest={} if state == "OPEN" and armed else None,
                statusCheckRollup=[dict(name="test", status="COMPLETED", conclusion="SUCCESS")])


@pytest.fixture
def ship_ledger(monkeypatch, tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    monkeypatch.setenv("CREW_LEDGER_PATH", str(ledger.path))
    # Individual shipping tests provide their own GitHub responses for arming.
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    ledger.record("review_sign_off", pr_number=42, verdict="approved", head_sha=HEAD)
    return ledger


@pytest.mark.parametrize(("error", "verified", "failure", "merged"), [
    (CLEAN, snapshot(armed=False), None, True),
    (CLEAN, snapshot(armed=False), "did not confirm", False),
    (CLEAN, snapshot(armed=False), "Head SHA changed after preflight", False),
    (CLEAN, snapshot(state="MERGED"), "requires an open", None),
    (CLEAN, snapshot(NEW, armed=False), "head moved", None),
    (CLEAN, dict(snapshot(armed=False), isDraft=True), "requires an open", None),
    (CLEAN, dict(snapshot(armed=False), isCrossRepository=True), "requires an open", None),
    (CLEAN, dict(snapshot(armed=False), baseRefName="other"), "requires an open", None),
    (CLEAN, snapshot(), "already enabled", None),
    (CLEAN, dict(snapshot(armed=False), mergeable="CONFLICTING"), "Merge conflict with main", None),
    (CLEAN, dict(snapshot(armed=False), statusCheckRollup=[dict(name="test", conclusion="FAILURE")]),
     "CI FAILURE: test", None),
    (CLEAN, dict(snapshot(armed=False), statusCheckRollup=[dict(name="test", status="QUEUED")]),
     "CI QUEUED: test", None),
    (CLEAN, snapshot(armed=False), "High: fix this", None),
    (CLEAN, None, "latest reviewer sign-off is not approved", None),
    ("Head SHA changed", None, "Head SHA changed", None),
    ("Resource not accessible by personal access token", None, "Resource not accessible", None),
    ("Unexpected error", None, "Unexpected error", None),
])
def test_ship_handles_only_clean_enable_rejection(monkeypatch, ship_ledger, error, verified, failure, merged):
    calls = []
    merge_cmd = ["gh", "api", "--hostname", "github.com", "--method", "PUT",
                 f"repos/{REPO}/pulls/42/merge", "-f", "merge_method=merge", "-f", f"sha={HEAD}"]

    def gh(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:4] == ["gh", "pr", "view", "42"]:
            data = verified if len(calls) == 7 else snapshot(armed=False)
            assert data is not None, "unexpected PR read after enable failure"
        elif cmd[:3] == ["gh", "api", "graphql"]:
            # The enable is the sixth gh call: the expected reads ran
            # first and no extra round trip slipped in before it.
            assert len(calls) == 6
            assert f"head={HEAD}" in cmd
            assert any("enablePullRequestAutoMerge" in arg and "expectedHeadOid: $head" in arg for arg in cmd)
            data = {"data": {"enablePullRequestAutoMerge": None}, "errors": [{
                "type": "UNPROCESSABLE", "path": ["enablePullRequestAutoMerge"], "message": error,
            }]}
            if failure == "latest reviewer sign-off is not approved":
                ship_ledger.record("review_sign_off", pr_number=42, verdict="changes_requested", head_sha=HEAD)
            return Mock(returncode=1, communicate=Mock(return_value=(json.dumps(data).encode(),
                                                                     f"gh: {error}\n".encode())))
        elif "PUT" in cmd:
            # The merge PUT is call 11: reject extra pre-merge round trips.
            assert merged is not None and len(calls) == 11
            assert cmd == merge_cmd
            if failure == "Head SHA changed after preflight":
                # GitHub rejects the pinned write if the head moves after the final read.
                return Mock(returncode=1, communicate=Mock(return_value=(
                    b'{"message": "Head SHA changed after preflight"}', b"gh: HTTP 409\n",
                )))
            data = {"merged": merged}
        else:
            assert cmd[:4] == ["gh", "api", "--hostname", "github.com"]
            assert cmd[4] in (f"repos/{REPO}/pulls/42/reviews", f"repos/{REPO}/pulls/42/comments",
                              f"repos/{REPO}/issues/42/comments")
            data = [[]]
            if len(calls) > 7 and failure == "High: fix this" and cmd[4].endswith("pulls/42/comments"):
                data = [[{"user": {"type": "Bot"}, "body": failure, "commit_id": HEAD}]]
        return Mock(returncode=0, communicate=Mock(return_value=(json.dumps(data).encode(), b"")))

    monkeypatch.setattr(tools.subprocess, "Popen", gh)
    monkeypatch.setattr(flow, "_watch_auto_merge", watch := AsyncMock())
    config = CrewConfig(ledger_path=str(ship_ledger.path), deadline_iso=CONFIG.deadline_iso)
    review = flow.ReviewAttempt(BRANCH, target=tools.TaskPR(BRANCH, 42, HEAD), before=0)
    # The ship path under test is _ship_once itself — the router's
    # merger node calls it, and the failure cases raise from inside it.
    ship = flow._ship_once(config, review, [])
    if failure is None:
        # Merge confirmed at the approved head: the confirmation wording
        # and the head value are the properties, not the full sentence.
        outcome, result = asyncio.run(ship)
        assert outcome == "merged"
        assert "GitHub confirmed PR #42 merged" in result
        assert HEAD in result
        assert not review.delivery_status
    else:
        with pytest.raises(RuntimeError, match=failure):
            asyncio.run(ship)
    assert review.merged is (merged is True)
    watch.assert_not_awaited()
    assert calls.count(merge_cmd) == (merged is not None)
    # Only the verified path gets the fallback revalidation read; reject extra PR views.
    assert sum(cmd[:4] == ["gh", "pr", "view", "42"] for cmd in calls) == (3 if verified else 2)


@pytest.mark.parametrize("after_wait", ["green", "moved", "limit"])
def test_ship_waits_for_green_and_refreshes_preflight(monkeypatch, ship_ledger, after_wait):
    green = snapshot(armed=False)
    queued = dict(green, statusCheckRollup=[dict(name="test", status="QUEUED")])
    observed = []
    arm = Mock()
    scan = Mock(return_value=[])
    config = CrewConfig(ledger_path=str(ship_ledger.path), deadline_iso=CONFIG.deadline_iso)
    review = flow.ReviewAttempt(BRANCH, target=tools.TaskPR(BRANCH, 42, HEAD), before=0)

    async def sleep(seconds):
        assert observed == [queued, queued]
        assert "CI QUEUED: test" in review.delivery_status
        scan.assert_called_once_with(REPO, 42, queued)
        arm.assert_not_called()
        if after_wait == "limit":
            raise flow.TaskTimeLimitExceeded()

    snapshots = iter([queued, queued, snapshot(NEW) if after_wait == "moved" else green, green])

    def view(repo, number, fields):
        observed.append(next(snapshots))
        return observed[-1]

    def enable(*args):
        assert observed == [queued, queued, green, green]
        assert [call.args for call in scan.call_args_list] == [(REPO, 42, queued), (REPO, 42, green)]
        return "PR_node"

    arm.side_effect = enable
    monkeypatch.setattr(tools, "_pr_view", view)
    monkeypatch.setattr(tools, "_ship_findings", scan)
    monkeypatch.setattr(tools, "merge_pr", arm)
    monkeypatch.setattr(flow.asyncio, "sleep", sleep)
    monkeypatch.setattr(flow, "_watch_auto_merge", watch := AsyncMock(return_value=[]))
    ship = flow._ship_once(config, review, [])
    if after_wait == "green":
        outcome, result = asyncio.run(ship)
        assert outcome == "merged"
        assert "GitHub confirmed PR #42 merged" in result
        arm.assert_called_once_with(REPO, 42, HEAD)
        watch.assert_awaited_once_with(config, 42, "PR_node", HEAD, review=review)
    else:
        error = (pytest.raises(flow.TaskTimeLimitExceeded) if after_wait == "limit"
                 else pytest.raises(RuntimeError, match="head moved"))
        with error:
            asyncio.run(ship)
        arm.assert_not_called()
        watch.assert_not_called()


@pytest.mark.parametrize("blocker", ["bot", "ci", "ci during wait"])
def test_ship_repairs_preflight_blocker_before_first_enable(monkeypatch, ship_ledger, blocker):
    head = HEAD
    events = []
    old = snapshot(armed=False)
    if blocker == "ci":
        old["statusCheckRollup"] = [dict(name="test", conclusion="FAILURE")]
    if blocker == "ci during wait":
        old["statusCheckRollup"] = []
    new = snapshot(NEW, armed=False)

    def gh(cmd, **kwargs):
        if cmd[:4] == ["gh", "pr", "view", "42"]:
            if cmd[-1] == "headRefOid,state,autoMergeRequest,mergeable,statusCheckRollup":
                if head == HEAD:
                    assert blocker == "ci during wait" and events == ["scan old"]
                    return json.dumps(dict(old, statusCheckRollup=[dict(name="test", conclusion="FAILURE")]))
                assert head == NEW and events == ["scan old", "repair"]
                events.append("CI green")
            return json.dumps(old if head == HEAD else new)
        if cmd[:3] == ["gh", "api", "graphql"]:
            assert events == ["scan old", "repair", "CI green", "review", "scan new"]
            assert any("enablePullRequestAutoMerge" in arg and "expectedHeadOid: $head" in arg for arg in cmd)
            assert f"head={NEW}" in cmd
            events.append("enable")
            return "{}"
        assert cmd[:4] == ["gh", "api", "--hostname", "github.com"]
        if cmd[4] == f"repos/{REPO}/pulls/42/comments":
            events.append("scan old" if head == HEAD else "scan new")
            if blocker == "bot":
                return json.dumps([[{"user": {"type": "Bot"}, "body": "**Critical:** fix this", "commit_id": HEAD}]])
        return "[[]]"

    async def repair(messages, *, session):
        nonlocal head
        assert events == ["scan old"]
        assert ("fix this" if blocker == "bot" else "CI FAILURE: test") in messages[0].text
        assert "Do not open a new PR" in messages[0].text
        events.append("repair")
        head = NEW
        return _tool_response("updated PR #42")

    async def review(**kw):
        events.append("review")
        ship_ledger.record("review_sign_off", pr_number=42, verdict="approved", head_sha=NEW)
        return _text_response("Reviewed PR #42 again")

    monkeypatch.setattr(flow, "_verify_builder_pr", verify := Mock(return_value=tools.TaskPR(BRANCH, 42, NEW)))
    monkeypatch.setattr(tools, "_run", gh)
    monkeypatch.setattr(flow, "_watch_auto_merge", watch := AsyncMock(return_value=[]))
    roles = {"builder": Mock(run=repair), "reviewer": Mock(run=review)}
    config = CrewConfig(ledger_path=str(ship_ledger.path), deadline_iso=CONFIG.deadline_iso)
    attempt = flow.ReviewAttempt(BRANCH, target=tools.TaskPR(BRANCH, 42, HEAD), before=0)
    # The router's merger-node sequence, spelled out: _ship_once finds
    # the blocker, the builder repairs it, the reviewer re-reviews,
    # and _ship_once runs again on the new head. No wrapper stands
    # between the test and the ship path the router takes.
    outcome, detail = asyncio.run(flow._ship_once(config, attempt, []))
    assert outcome == "repair"
    response = asyncio.run(flow._repair_pr(
        config, roles["builder"], object(), attempt, [], detail))
    attempt.delivery_status = ""  # Formal review uses the usual settlement rules.
    reviewer = roles["reviewer"]
    outputs = []
    outputs.append(asyncio.run(flow._run_reviewer(
        reviewer, response, reviewer.create_session(), attempt, config, outputs)))
    outcome, result = asyncio.run(flow._ship_once(config, attempt, outputs))
    assert outcome == "merged"
    assert "GitHub confirmed PR #42 merged" in result
    assert events == ["scan old", "repair", "CI green", "review", "scan new", "enable"]
    verify.assert_called_once_with(REPO, BRANCH)
    watch.assert_awaited_once_with(config, 42, "PR_node", NEW, review=attempt)


@pytest.mark.parametrize("conflict", [False, True])
def test_watch_polls_then_disarms_on_blockers(monkeypatch, conflict):
    pending = snapshot()
    blocked = snapshot()
    if conflict:
        blocked["mergeable"] = "CONFLICTING"
    else:
        blocked["statusCheckRollup"] = [dict(name="test", status="COMPLETED", conclusion="FAILURE")]
    monkeypatch.setattr(tools, "_pr_view", Mock(side_effect=[pending, blocked]))
    monkeypatch.setattr(tools, "_auto_merge", disarm := Mock())
    monkeypatch.setattr(flow.asyncio, "sleep", sleep := AsyncMock())
    calls = []

    def gh(cmd, **kw):
        calls.append(cmd)
        if len(calls) == 5:  # second round, inline review comment
            return json.dumps([[{"user": {"type": "Bot"}, "body": "**High:** fix this", "commit_id": HEAD},
                                {"user": {"type": "User"}, "body": "High: ignore human text"},
                                {"user": {"type": "Bot"}, "body": "Critical: old head", "commit_id": NEW}]])
        return "[[]]"

    monkeypatch.setattr(tools, "_run", gh)
    findings = asyncio.run(flow._watch_auto_merge(CONFIG, 42, "PR_node", HEAD))
    sleep.assert_awaited_once_with(300)
    disarm.assert_called_once_with(REPO, "PR_node")
    # Watch polling made exactly the expected gh calls across the two
    # rounds: no extra round trips.
    assert len(calls) == 6
    assert findings[0] == ("Merge conflict with main" if conflict else "CI FAILURE: test")
    # Reject extra findings from human comments or stale heads.
    assert len(findings) == 2 and "fix this" in findings[1]


def test_watch_disarms_on_moved_head(monkeypatch):
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=snapshot(NEW)))
    monkeypatch.setattr(tools, "_auto_merge", disarm := Mock())
    with pytest.raises(RuntimeError, match="head moved"):
        asyncio.run(flow._watch_auto_merge(CONFIG, 42, "PR_node", HEAD))
    disarm.assert_called_once_with(REPO, "PR_node")


def test_watch_disarms_when_cancelled(monkeypatch):
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=snapshot()))
    monkeypatch.setattr(tools, "_ship_findings", Mock(return_value=[]))
    monkeypatch.setattr(tools, "_auto_merge", disarm := Mock())
    monkeypatch.setattr(flow.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(flow._watch_auto_merge(CONFIG, 42, "PR_node", HEAD))
    disarm.assert_called_once_with(REPO, "PR_node")


@pytest.mark.parametrize("second_blocker", [False, True])
def test_ship_repairs_same_pr_once_and_requires_new_approval(monkeypatch, ship_ledger, second_blocker):
    monkeypatch.setattr(tools, "_armable_pr", Mock(side_effect=[snapshot(armed=False), snapshot(NEW, armed=False)]))
    monkeypatch.setattr(tools, "_ship_findings", Mock(return_value=[]))
    monkeypatch.setattr(tools, "merge_pr", arm := Mock(return_value="PR_node"))
    monkeypatch.setattr(flow, "_watch_auto_merge", AsyncMock(
        side_effect=[["High: fix this"], ["still broken"] if second_blocker else []],
    ))

    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=snapshot(NEW, armed=False)))

    async def review(**kw):
        ship_ledger.record("review_sign_off", pr_number=42, verdict="approved", head_sha=NEW)
        return _text_response("Reviewed PR #42 again")

    builder = FakeAgent([_tool_response("updated PR #42")], name="builder")
    roles = {"builder": builder, "reviewer": Mock(run=review)}
    session = builder.create_session()
    config = CrewConfig(ledger_path=str(ship_ledger.path), deadline_iso=CONFIG.deadline_iso)
    attempt = flow.ReviewAttempt(BRANCH, target=tools.TaskPR(BRANCH, 42, HEAD), before=0)
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=tools.TaskPR(BRANCH, 42, NEW)))
    # One repair round, then a fresh review and a second _ship_once —
    # the router's merger-node sequence. A second blocker comes back
    # as a ("repair", ...) outcome here; deciding the run is out of
    # repair rounds is the router's job, not the ship path's.
    outcome, detail = asyncio.run(flow._ship_once(config, attempt, []))
    assert outcome == "repair"
    response = asyncio.run(flow._repair_pr(config, roles["builder"], session, attempt, [], detail))
    attempt.delivery_status = ""  # Formal review uses the usual settlement rules.
    reviewer = roles["reviewer"]
    outputs = []
    outputs.append(asyncio.run(flow._run_reviewer(
        reviewer, response, reviewer.create_session(), attempt, config, outputs)))
    outcome, detail = asyncio.run(flow._ship_once(config, attempt, outputs))
    if second_blocker:
        assert outcome == "repair"
        assert detail == ["still broken"]
    else:
        assert outcome == "merged"
        assert "GitHub confirmed PR #42 merged" in detail
    assert builder.sessions == [session]
    assert "Do not open a new PR" in builder.calls[0][0].text
    assert [call.args for call in arm.call_args_list] == [(REPO, 42, HEAD), (REPO, 42, NEW)]


@pytest.mark.parametrize("end", ["merged", "blocked", "stale approval"])
def test_no_edit_ship_reviews_existing_head_without_builder(monkeypatch, tmp_path, end):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso=CONFIG.deadline_iso)
    ledger.record("review_sign_off", pr_number=42, issue_number=7, verdict="approved", head_sha=HEAD)
    existing = dict(snapshot(armed=False), headRefName="existing-work")
    if end == "blocked":
        existing["statusCheckRollup"] = [dict(name="test", conclusion="FAILURE")]
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=existing))
    monkeypatch.setattr(tools, "_run", Mock(return_value="[[]]"))
    monkeypatch.setattr(tools, "merge_pr", arm := Mock(return_value="PR_node"))
    monkeypatch.setattr(flow, "_watch_auto_merge", watch := AsyncMock(return_value=[]))
    attempt = flow.ReviewAttempt(BRANCH, issue_number=7)
    target = tools.TaskPR("existing-work", 42, HEAD)

    async def review(messages, *, session):
        assert tools._review_context.get().target == target
        assert f"PR #42 at head {HEAD}" in messages[0].text
        if end != "stale approval":
            ledger.record("review_sign_off", pr_number=42, issue_number=7, verdict="approved", head_sha=HEAD)
        return _text_response("review complete")

    builder = Mock()
    roles = {"planner": FakeAgent([_text_response("Files: []\nReview and ship the existing PR.")]),
             "builder": builder, "reviewer": Mock(run=review), "merger": Mock()}
    task = flow.run_task(roles, "[ship] Merge PR #42\n\nSee also PR #99.", config, review=attempt)
    if end == "merged":
        outputs = asyncio.run(task)
        assert "GitHub confirmed PR #42 merged" in str(outputs[-1])
        arm.assert_called_once_with(REPO, 42, HEAD)
        watch.assert_awaited_once_with(config, 42, "PR_node", HEAD, review=attempt)
    else:
        with pytest.raises(flow.TaskStalled) as err:
            asyncio.run(task)
        outputs = err.value.outputs
        assert err.value.reason == ("pr_blocked" if end == "blocked" else "no_review")
        if end == "blocked":
            assert "CI FAILURE: test" in str(err.value)
        arm.assert_not_called()
        watch.assert_not_called()
    builder.create_session.assert_not_called()
    builder.run.assert_not_called()
    assert flow.builder_tool_calls(outputs) is None
    assert flow.agent_summaries(outputs)[1] == ("reviewer", "review complete")


@pytest.mark.parametrize("title", [
    "[ship] Rebase and merge PR #42",
    "Rebase and merge PR #42",
    "Merge PR #42 (spend.py cache-write pricing)",
    "[ship] Merge PR #42 (spend.py cache-write pricing)",
])
def test_no_edit_ship_accepts_default_ship_merge_titles(monkeypatch, tmp_path, title):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso=CONFIG.deadline_iso)
    ledger.record("review_sign_off", pr_number=42, issue_number=7, verdict="approved", head_sha=HEAD)
    existing = dict(snapshot(armed=False), headRefName="existing-work")
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=existing))
    monkeypatch.setattr(tools, "_run", Mock(return_value="[[]]"))
    monkeypatch.setattr(tools, "merge_pr", arm := Mock(return_value="PR_node"))
    monkeypatch.setattr(flow, "_watch_auto_merge", watch := AsyncMock(return_value=[]))
    attempt = flow.ReviewAttempt(BRANCH, issue_number=7)
    target = tools.TaskPR("existing-work", 42, HEAD)

    async def review(messages, *, session):
        assert tools._review_context.get().target == target
        assert f"PR #42 at head {HEAD}" in messages[0].text
        ledger.record("review_sign_off", pr_number=42, issue_number=7, verdict="approved", head_sha=HEAD)
        return _text_response("review complete")

    builder = Mock()
    roles = {"planner": FakeAgent([_text_response("Files: []\nReview and ship the existing PR.")]),
             "builder": builder, "reviewer": Mock(run=review), "merger": Mock()}
    outputs = asyncio.run(flow.run_task(roles, title, config, review=attempt))
    assert "GitHub confirmed PR #42 merged" in str(outputs[-1])
    arm.assert_called_once_with(REPO, 42, HEAD)
    watch.assert_awaited_once_with(config, 42, "PR_node", HEAD, review=attempt)
    builder.create_session.assert_not_called()
    builder.run.assert_not_called()
    assert flow.builder_tool_calls(outputs) is None


@pytest.mark.parametrize("interrupted", [False, True])
def test_no_edit_ship_rejection_stalls_without_requeue(monkeypatch, tmp_path, interrupted):
    from crew import __main__ as main

    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso=CONFIG.deadline_iso)
    findings = "Fix the regression before merging."
    task = "[ship] Merge PR #42"

    async def reject(messages, *, session):
        assert tools._review_context.get().target == tools.TaskPR("existing-work", 42, HEAD)
        ledger.record("review_sign_off", pr_number=42, issue_number=7,
                      verdict="changes_requested", head_sha=HEAD, notes=findings)
        if interrupted:
            raise RuntimeError("workflow interrupted after review")
        return _text_response("review complete")

    roles = {"planner": FakeAgent([_text_response("Files: []\nReview and ship the existing PR.")]),
             "builder": Mock(), "reviewer": Mock(run=reject), "merger": Mock()}
    monkeypatch.setattr(main, "ensure_task_branch", lambda *args: BRANCH)
    monkeypatch.setattr(main, "build_roles", lambda _: roles)
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=dict(snapshot(armed=False), headRefName="existing-work")))
    monkeypatch.setattr(tools, "merge_pr", arm := Mock())
    monkeypatch.setattr(main, "requeue_task_issue", requeue := Mock())
    monkeypatch.setattr(main, "close_task_issue", close := Mock())
    monkeypatch.setattr(main, "tag_task_stalled", tag := Mock())
    monkeypatch.setattr(main, "report_stalled", report := Mock())
    # The router posts the verified plan as a comment (issue #295)
    # via the production wiring; mock it like the other feedback posts.
    monkeypatch.setattr(main, "comment_on_task_issue", Mock())

    assert main.run_one_task(config, ledger, task, issue_number=7) == 1
    roles["builder"].create_session.assert_not_called()
    roles["builder"].run.assert_not_called()
    arm.assert_not_called()
    requeue.assert_not_called()
    events = [row for row in ledger.entries() if row["event"].startswith("task_")]
    assert {"task_started", "task_stalled"} <= {row["event"] for row in events}
    # Settled exactly once: one terminal event, and no other.
    terminal = [row["event"] for row in events
                if row["event"] in ("task_stalled", "task_finished", "task_failed")]
    assert terminal == ["task_stalled"]
    stalled_event = next(row for row in events if row["event"] == "task_stalled")
    assert stalled_event["reason"] == "review"
    summary = report.call_args.args[2]
    report.assert_called_once_with(REPO, task, summary, reason="review", issue_number=7)
    for detail in (f"https://github.com/{REPO}/pull/42", HEAD, findings, "Human action needed"):
        assert detail in summary
    close.assert_called_once_with(REPO, 7, f"Stalled: review\n\n{summary}", not_planned=True)
    tag.assert_called_once_with(REPO, 7)


@pytest.mark.parametrize("task", [
    "[ship] Implement changes for PR #42",
    "Prepare a PR\n\n[ship] Ship PR #42",
    "[ship] Merge PR #42 after editing README.md",
    "Merge PR #42 and fix the ledger",
])
def test_empty_plan_cannot_select_existing_pr(monkeypatch, task):
    """An empty plan is rejected at the gate and re-planned — it
    never selects an existing PR. The re-plan is a valid plan with
    files, and the run proceeds on it."""
    monkeypatch.setattr(tools, "_pr_view", view := Mock())
    monkeypatch.setattr(flow, "_verify_builder_pr", lambda repo, branch: tools.TaskPR(BRANCH, 42, HEAD))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    # The ship path is incidental here (the reviewer records no
    # sign-off); mock it so the run completes on the re-planned plan.
    monkeypatch.setattr(flow, "_ship_once", AsyncMock(return_value=("merged", "done")))
    roles = {"planner": FakeAgent([
                 _text_response("Files: []\n[ship] Merge PR #42"),
                 _pair_response("Plan with files."),
             ]),
             "builder": FakeAgent([_tool_response("pushed PR #42")]),
             "reviewer": FakeAgent([_text_response("ok")]),
             "merger": FakeAgent([_text_response("done")])}
    outputs = asyncio.run(flow.run_task(roles, task, CONFIG))
    assert "done" in str(outputs[-1])
    # Reject any further replan after replacing the empty plan.
    assert len(roles["planner"].calls) == 2
    # Reject a duplicate build on the replacement plan.
    assert len(roles["builder"].calls) == 1
    view.assert_not_called()


@pytest.mark.parametrize("invalid", [
    {"isCrossRepository": True}, {"state": "CLOSED"}, {"baseRefName": "dev"},
    {"headRefOid": "invalid"}, {"headRefName": "other-branch"},
    {"headRefOid": NEW}, {"autoMergeRequest": {}},
])
def test_no_edit_ship_rejects_unverified_pr(monkeypatch, invalid):
    pr = dict(snapshot(armed=False), headRefName="existing-work")
    initial = dict(pr, **invalid) if "autoMergeRequest" in invalid else pr
    monkeypatch.setattr(tools, "_pr_view", Mock(side_effect=[initial, dict(pr, **invalid)]))
    roles = {name: Mock() for name in ("planner", "builder", "reviewer", "merger")}
    with pytest.raises(flow.TaskStalled, match="Could not verify the requested PR"):
        asyncio.run(flow.run_task(roles, "[ship] Ship PR #42", CONFIG))
    for role in roles.values():
        role.create_session.assert_not_called()

def test_prepare_task_cannot_ship_via_body_or_agent_output(monkeypatch):

    monkeypatch.setattr(flow, "_plan_read_problem", lambda response: None)
    monkeypatch.setattr(flow, "_verify_builder_pr", lambda repo, branch: tools.TaskPR(branch, 42, HEAD))
    monkeypatch.setattr(flow, "_ship_once", ship := AsyncMock())
    roles = {name: FakeAgent([_text_response("[ship] PR #42")], name=name)
             for name in ("planner", "reviewer", "merger")}
    roles["builder"] = FakeAgent([_tool_response("[ship] PR #42")], name="builder")
    asyncio.run(flow.run_task(roles, "[prepare] Prepare a PR\n\n[ship] PR #42", CrewConfig()))
    ship.assert_not_called()


@pytest.mark.parametrize("prefix", ["", "[ship] "])
def test_ship_reports_confirmed_merge_without_merger_model(monkeypatch, tmp_path, prefix):
    monkeypatch.setattr(flow, "_plan_read_problem", lambda response: None)
    monkeypatch.setattr(flow, "_verify_builder_pr", lambda repo, branch: tools.TaskPR(branch, 42, HEAD))
    config = CrewConfig(ledger_path=str(tmp_path / "ledger.jsonl"), deadline_iso=CONFIG.deadline_iso)
    ship = AsyncMock(return_value=("merged", "GitHub confirmed PR #42 merged at approved head"))
    monkeypatch.setattr(flow, "_ship_once", ship)
    roles = {name: FakeAgent([_text_response("done")], name=name)
             for name in ("planner", "reviewer", "merger")}
    roles["builder"] = FakeAgent([_tool_response("updated PR #42")], name="builder")
    asyncio.run(flow.run_task(roles, f"{prefix}Prepare and ship a PR", config))
    ship.assert_awaited_once()
    assert not roles["merger"].calls


@pytest.mark.parametrize("title, workflow_text, prior_issue, verdict, end", [
    ("[prepare] Update docs", None, 7, "approved", "prepare"),
    ("Update docs", None, 7, "changes_requested", "requeue"),
    ("Update docs", None, 8, "approved", "merged"),
    ("[ship] Update docs", None, 8, "approved", "merged"),
    ("[heartbeat pr 1 until 2099-01-01T00:00:00Z] [prepare] Update docs",
     "[prepare] Update docs\n\nObserved heartbeat change", 8, "approved", "merged"),
    ("Update docs", None, 7, "approved", "already eligible"),
    ("Update docs", None, 7, "approved", "direct merge rejected"),
], ids=["prepare", "requeue", "default-ship", "legacy-ship", "heartbeat", "already-eligible",
        "direct-merge-rejected"])
def test_issue_delivery_uses_original_title(
    monkeypatch, ship_ledger, title, workflow_text, prior_issue, verdict, end,
):
    from crew import __main__ as main

    ship_ledger.record("review_sign_off", issue_number=prior_issue, pr_number=42,
                       verdict="changes_requested", head_sha=HEAD)
    config = CrewConfig(ledger_path=str(ship_ledger.path), deadline_iso=CONFIG.deadline_iso)
    monkeypatch.setattr(main, "ensure_task_branch", lambda *args: BRANCH)
    for name in ("close_task_issue", "tag_task_stalled", "comment_on_task_issue", "report_stalled", "requeue_task_issue"):
        monkeypatch.setattr(main, name, Mock())
    monkeypatch.setattr(main, "settlement_note_posted", Mock(return_value=False))
    monkeypatch.setattr(flow, "_plan_read_problem", lambda response: None)
    # The repair must deliver a new head, so the builder-PR mock
    # returns NEW for the initial build and a newer head afterwards.
    newer = "c" * 40
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(side_effect=[tools.TaskPR(BRANCH, 42, NEW),
                                          tools.TaskPR(BRANCH, 42, newer),
                                          tools.TaskPR(BRANCH, 42, newer)]))
    monkeypatch.setattr(flow, "_wait_for_checks", checks := AsyncMock(return_value=[]))
    monkeypatch.setattr(tools, "_armable_pr", Mock(return_value=snapshot(NEW, armed=False)))
    monkeypatch.setattr(tools, "_ship_findings", Mock(return_value=[]))
    monkeypatch.setattr(tools, "_pr_view", Mock(side_effect=[snapshot(NEW), snapshot(NEW, state="MERGED")]))
    monkeypatch.setattr(flow.asyncio, "sleep", poll := AsyncMock())
    monkeypatch.setattr(tools, "merge_pr", arm := Mock(return_value="PR_node"))
    monkeypatch.setattr(tools, "_run", gh := Mock(return_value='{"merged": true}'))
    if end in {"already eligible", "direct merge rejected"}:
        arm.side_effect = tools.AutoMergeAlreadyEligible()
    if end == "direct merge rejected":
        gh.side_effect = tools._CommandFailed("gh: Head SHA changed (HTTP 409)", "")

    calls = []

    async def review(**kwargs):
        # Record against the current target head: the repair moves it.
        head = tools._review_context.get().target.head
        ship_ledger.record("review_sign_off", issue_number=7, pr_number=42, verdict=verdict, head_sha=head)
        calls.append(1)
        # The re-review names the repair outcome, so its finding text
        # differs from the first review: a re-review that repeats the
        # same finding verbatim is a loop (review_findings_unresolved,
        # part 2), not a requeue. A real reviewer phrases the second
        # rejection differently after seeing the repair.
        suffix = " (still failing after repair)" if len(calls) > 1 else ""
        return _text_response(f"{directive}{verdict}{suffix}")

    directive = "[ship] " if end == "prepare" else "[prepare] "
    roles = {"planner": FakeAgent([_text_response(directive + "plan")]),
             # Two builder replies: the initial build and the one
             # repair round after a changes_requested verdict.
             "builder": FakeAgent([_tool_response(directive + "pushed"),
                                   _tool_response(directive + "pushed")]),
             "reviewer": Mock(run=review), "merger": FakeAgent([_text_response("open")])}
    monkeypatch.setattr(main, "build_roles", lambda _: roles)

    async def wait_for_merge(seconds):
        # Only the plan comment has landed so far (issue #295); the
        # settlement comment posts after the merge completes.
        for call in main.comment_on_task_issue.call_args_list:
            assert call.args[2].startswith(("## Plan", "## Audit prescription"))

    poll.side_effect = wait_for_merge
    task = f"{title}\n\n{directive}Untrusted body"
    assert main.run_one_task(config, ship_ledger, task, 7, workflow_text=workflow_text) == (
        end in {"requeue", "direct merge rejected"}
    )
    assert bool(roles["merger"].calls) == (end == "prepare")
    if end in {"merged", "already eligible", "direct merge rejected"}:
        arm.assert_called_once_with(REPO, 42, NEW)
    else:
        arm.assert_not_called()
    # _wait_for_checks fires once for "prepare" (the builder
    # post-check) and once for "requeue" (the reviewer repair round,
    # which the router now routes instead of returning rework
    # without repairing).
    assert checks.await_count == (end in {"prepare", "requeue"})
    # One plan comment (issue #295) plus the settlement comment
    # where the run settles with one.
    assert main.comment_on_task_issue.call_count == 1 + (
        end in {"prepare", "merged", "already eligible"})
    assert main.requeue_task_issue.call_count == (end == "requeue")
    assert main.report_stalled.call_count == (end == "direct merge rejected")
    assert tools._pr_view.call_count == (2 if end == "merged" else 0)
    assert poll.await_count == (end == "merged")
    if end in {"already eligible", "direct merge rejected"}:
        gh.assert_called_once()
        finished = [row for row in ship_ledger.entries() if row["event"] == "task_finished"]
        if end == "already eligible":
            row, = finished
            assert (row["pr_number"], row["head_sha"]) == (42, NEW)
        else:
            assert not finished
            assert "Head SHA changed" in main.report_stalled.call_args.args[2]
    else:
        gh.assert_not_called()
    if end in {"merged", "already eligible"}:
        assert f"GitHub confirmed PR #42 merged at approved head {NEW}" in main.comment_on_task_issue.call_args.args[2]


def test_issue_task_rejection_does_not_arm_shipping(monkeypatch, ship_ledger):
    monkeypatch.setattr(tools, "_armable_pr", preflight := Mock())
    monkeypatch.setattr(tools, "merge_pr", arm := Mock())
    ship_ledger.record(
        "review_sign_off", issue_number=7, pr_number=42,
        verdict="changes_requested", head_sha=HEAD,
    )

    config = CrewConfig(ledger_path=str(ship_ledger.path), deadline_iso=CONFIG.deadline_iso)
    attempt = flow.ReviewAttempt(BRANCH, 7, tools.TaskPR(BRANCH, 42, HEAD), before=1)
    outcome, status = asyncio.run(flow._ship_once(config, attempt, []))

    assert outcome == "rework"
    assert status == "PR #42 needs rework; the crew did not merge it."
    preflight.assert_not_called()
    arm.assert_not_called()


@pytest.mark.parametrize("end", ["green", "red", "timeout", "cost"])
def test_prepare_repair_checks_new_head_or_reports_stall(monkeypatch, tmp_path, end):
    from crew import __main__ as main, spend

    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso=CONFIG.deadline_iso,
                        task_time_limit_minutes=0.005 if end == "timeout" else 59)
    pending = dict(snapshot(armed=False), mergeable="UNKNOWN", statusCheckRollup=[])
    failure = dict(snapshot(armed=False), statusCheckRollup=[
        dict(context="test", state="FAILURE", targetUrl="https://example.test/run/1"),
    ])
    queued = dict(snapshot(NEW, armed=False), statusCheckRollup=[dict(name="test", status="QUEUED")])
    last = (snapshot(NEW, armed=False) if end == "green" else
            dict(failure, headRefOid=NEW, statusCheckRollup=[
                dict(name="test", conclusion="FAILURE", detailsUrl="https://example.test/run/2"),
            ]))
    snapshots = iter([pending, failure, queued, last])
    observed = []

    def gh(cmd, *, raw_stdout):
        assert raw_stdout and cmd[:4] == ["gh", "pr", "view", "42"]
        pr = next(snapshots)
        observed.append(pr)
        return json.dumps(pr)

    async def sleep(seconds):
        if end == "timeout" and observed[-1] is queued:
            await asyncio.Future()  # Cancelled by the real attempt timeout.

    builder = FakeAgent([_tool_response("pushed PR #42"), _tool_response("fixed PR #42")])
    if end == "cost":
        reply = builder.run

        async def run_builder(*args, **kwargs):
            # The initial build and repair each cost $2; they share the $3 cap.
            spend.record_usage("gpt-6-2-sol", {"output_token_count": 200_000})
            return await reply(*args, **kwargs)

        builder.run = run_builder

    async def approve(messages, *, session):
        assert observed == [pending, failure, queued, last]
        assert NEW in messages[0].text
        ledger.record("review_sign_off", issue_number=7, pr_number=42, verdict="approved", head_sha=NEW)
        return _text_response("approved")

    roles = {"planner": FakeAgent([_text_response("plan")]), "builder": builder,
             "reviewer": Mock(run=AsyncMock(side_effect=approve)),
             "merger": FakeAgent([_text_response("left open")])}
    monkeypatch.setattr(main, "ensure_task_branch", lambda *args: BRANCH)
    monkeypatch.setattr(main, "build_roles", lambda config: roles)
    monkeypatch.setattr(main, "close_task_issue", Mock())
    monkeypatch.setattr(main, "tag_task_stalled", Mock())
    monkeypatch.setattr(main, "comment_on_task_issue", comment := Mock())
    monkeypatch.setattr(main, "settlement_note_posted", Mock(return_value=False))
    monkeypatch.setattr(main, "report_stalled", stalled := Mock())
    monkeypatch.setattr(flow, "spent_usd", lambda: 0)
    monkeypatch.setattr(spend, "TRACKER", spend.SpendTracker())
    monkeypatch.setattr(flow, "_plan_read_problem", lambda response: None)
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(side_effect=[
        tools.TaskPR(BRANCH, 42, HEAD), tools.TaskPR(BRANCH, 42, NEW),
    ]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(tools, "_run", gh)
    monkeypatch.setattr(flow.asyncio, "sleep", sleep)
    monkeypatch.setattr(tools, "merge_pr", arm := Mock())

    assert main.run_one_task(config, ledger, "[prepare] Prepare a PR", issue_number=7) == (end != "green")
    # Reject a second repair; the single repair reuses the build session.
    assert len(builder.calls) == 2 and builder.sessions[0] is builder.sessions[1]
    assert "CI FAILURE: test https://example.test/run/1" in builder.calls[1][0].text
    arm.assert_not_called()
    if end == "green":
        # The plan comment (issue #295) plus the settlement note.
        assert comment.call_count == 2
        assert comment.call_args_list[0].args[2].startswith("## Plan 1 — first plan")
        note = comment.call_args.args[2]
        assert f"PR: https://github.com/{REPO}/pull/42" in note
        assert f"Head SHA: `{NEW}`" in note
        stalled.assert_not_called()
        return
    # No settlement comment, but the plan comment (issue #295) posted.
    assert comment.call_count == 1
    assert comment.call_args.args[2].startswith("## Plan 1 — first plan")
    roles["reviewer"].run.assert_not_awaited()
    # A cap-exceeded stall is reason task_cap_exceeded; the detail
    # names the cap hit (task_cost_limit / task_time_limit).
    reason, detail = {
        "red": ("pr_blocked", "https://example.test/run/2"),
        "timeout": ("task_time_limit", "CI QUEUED: test"),
        "cost": ("task_cap_exceeded", "https://example.test/run/1"),
    }[end]
    # Reject conflicting terminal outcomes and duplicate writes of the same outcome.
    terminal = [e["event"] for e in ledger.entries()
                if e["event"] in ("task_finished", "task_stalled", "task_failed")]
    assert terminal == ["task_stalled"]
    assert stalled.call_args.kwargs["reason"] == reason
    summary = stalled.call_args.args[2]
    assert detail in summary and f"PR #42 at {HEAD if end == 'cost' else NEW}" in summary
