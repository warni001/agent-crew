"""Verification-only routing: the planner hands an already-open PR
to the reviewer without a plan (issue #384).

The planner's check is existence-only — an open PR on the task
branch — never a judgment that the PR satisfies the issue. That
judgment is the reviewer's alone; findings send the task back to
the planner for a real plan.
"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response

BRANCH = "crew/task-7"
HEAD = "a" * 40
REPO = tools.ALLOWED_REPO
CONFIG = CrewConfig(deadline_iso="2099-01-01T00:00:00+00:00")
FINDINGS = "The PR is missing the header on the auditor skill."


def _snapshot(head=HEAD, *, branch=BRANCH, armed=False):
    return dict(id="PR_node", headRefOid=head, state="OPEN", baseRefName="main",
                isCrossRepository=False, isDraft=False, mergeable="MERGEABLE",
                autoMergeRequest={} if armed else None,
                headRefName=branch,
                statusCheckRollup=[dict(name="test", status="COMPLETED", conclusion="SUCCESS")])


@pytest.mark.parametrize(("text", "expected"), [
    ("Verify PR #42", 42),
    ("Verify PR #42\nHanding the existing PR to the reviewer.", 42),
    ("Verify PR #42 ", 42),
    ("Files: []\nReview and ship the existing PR.", None),
    ("Question: May the PR ship?\nOptions: yes; no\nRecommendation: yes", None),
    ("Verify PR #0", None),
    ("Verify PR #42 please", 42),
    pytest.param("Verify PR #394 — Align plan-gate shell parsing with runtime (#393)",
                 394, id="pr-title-with-issue-reference"),
    ("Verify PR #42abc", None),
    ("Verify PR #", None),
    ("verify PR #42", None),
    ("Verify PR #abc", None),
    ("", None),
])
def test_verify_request_shape(text, expected):
    assert flow._verify_request(text) == expected


def test_verify_only_reviews_existing_head_without_builder(monkeypatch, tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso=CONFIG.deadline_iso)
    ledger.record("review_sign_off", pr_number=42, issue_number=7, verdict="approved", head_sha=HEAD)
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=_snapshot(armed=False)))
    monkeypatch.setattr(tools, "_run", Mock(return_value="[[]]"))
    monkeypatch.setattr(tools, "merge_pr", arm := Mock(return_value="PR_node"))
    monkeypatch.setattr(flow, "_watch_auto_merge", watch := AsyncMock(return_value=[]))
    attempt = flow.ReviewAttempt(BRANCH, issue_number=7)
    target = tools.TaskPR(BRANCH, 42, HEAD)
    comments = []

    async def review(messages, *, session):
        assert tools._review_context.get().target == target
        assert f"PR #42 at head {HEAD}" in messages[0].text
        ledger.record("review_sign_off", pr_number=42, issue_number=7, verdict="approved", head_sha=HEAD)
        return _text_response("review complete")

    builder = Mock()
    roles = {"planner": FakeAgent([_text_response("Verify PR #42 — Give the auditor skill a Role header")]),
             "builder": builder, "reviewer": Mock(run=review), "merger": Mock()}
    outputs = asyncio.run(flow.run_task(
        roles, "Give the auditor skill a Role header", config, review=attempt,
        comment=lambda repo, issue, body: comments.append(body)))
    assert "GitHub confirmed PR #42 merged" in str(outputs[-1])
    arm.assert_called_once_with(REPO, 42, HEAD)
    watch.assert_awaited_once_with(config, 42, "PR_node", HEAD, review=attempt)
    builder.create_session.assert_not_called()
    builder.run.assert_not_called()
    assert flow.builder_tool_calls(outputs) is None
    assert flow.agent_summaries(outputs)[1] == ("reviewer", "review complete")
    assert any("Verification request — PR #42" in body for body in comments)
    assert ("planner", "reviewer", "verification only: PR #42") in attempt.transitions


def test_verify_only_findings_route_back_to_planner(monkeypatch, tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso=CONFIG.deadline_iso)
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(return_value=tools.TaskPR(BRANCH, 42, HEAD)))
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=_snapshot(armed=False)))
    monkeypatch.setattr(flow, "spent_usd", lambda: 0.0)
    attempt = flow.ReviewAttempt(BRANCH, issue_number=7)
    comments = []
    calls = {"review": 0}

    async def review(messages, *, session):
        calls["review"] += 1
        if calls["review"] == 1:
            ledger.record("review_sign_off", pr_number=42, issue_number=7,
                          verdict="changes_requested", head_sha=HEAD, notes=FINDINGS)
        else:
            ledger.record("review_sign_off", pr_number=42, issue_number=7,
                          verdict="approved", head_sha=HEAD)
        return _text_response("review complete")

    merger_reply = _text_response("merger did its part")
    merger_reply.messages[-1].author_name = "merger"
    roles = {
        "planner": FakeAgent([_text_response("Verify PR #42"),
                              _pair_response("fix the PR")], name="planner"),
        "builder": FakeAgent([_tool_response("builder fixed it")], name="builder"),
        "reviewer": Mock(run=review),
        "merger": FakeAgent([merger_reply], name="merger"),
    }
    outputs = asyncio.run(flow.run_task(
        roles, "[prepare] Give the auditor skill a Role header", config,
        review=attempt, comment=lambda repo, issue, body: comments.append(body)))
    # Check who completed the flow, not the wording of the reply.
    assert [name for name, _ in flow.agent_summaries(outputs)][-1] == "merger"
    # Reject any replan beyond the one prompted by the findings.
    assert len(roles["planner"].calls) == 2
    second_input = " ".join(
        c.text for m in roles["planner"].calls[1] for c in m.contents if c.type == "text")
    assert FINDINGS in second_input
    # Reject a duplicate build after the findings-driven replan.
    assert len(roles["builder"].calls) == 1
    assert calls["review"] == 2
    assert ("reviewer", "planner", "reviewer_verify_insufficient: " + FINDINGS) in attempt.transitions
    assert any("## Plan 1 — amended plan after verification findings" in body for body in comments)


def test_verify_only_recorded_findings_route_back_to_planner(monkeypatch, tmp_path):
    """#417 short-circuit: findings already recorded against the
    verified head send a re-queued task back to the planner — the
    reviewer does not rediscover them first."""
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso=CONFIG.deadline_iso)
    # A re-queued task: the previous run's reviewer already recorded
    # findings against this head.
    ledger.record("review_sign_off", pr_number=42, issue_number=7,
                  verdict="changes_requested", head_sha=HEAD, notes=FINDINGS)
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(return_value=tools.TaskPR(BRANCH, 42, HEAD)))
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=_snapshot(armed=False)))
    monkeypatch.setattr(flow, "spent_usd", lambda: 0.0)
    attempt = flow.ReviewAttempt(BRANCH, issue_number=7)
    comments = []
    calls = {"review": 0}

    async def review(messages, *, session):
        calls["review"] += 1
        ledger.record("review_sign_off", pr_number=42, issue_number=7,
                      verdict="approved", head_sha=HEAD)
        return _text_response("review complete")

    merger_reply = _text_response("merger did its part")
    merger_reply.messages[-1].author_name = "merger"
    roles = {
        "planner": FakeAgent([_text_response("Verify PR #42"),
                              _pair_response("fix the PR")], name="planner"),
        "builder": FakeAgent([_tool_response("builder fixed it")], name="builder"),
        "reviewer": Mock(run=review),
        "merger": FakeAgent([merger_reply], name="merger"),
    }
    outputs = asyncio.run(flow.run_task(
        roles, "[prepare] Give the auditor skill a Role header", config,
        review=attempt, comment=lambda repo, issue, body: comments.append(body)))
    # Check who completed the flow, not the wording of the reply.
    assert [name for name, _ in flow.agent_summaries(outputs)][-1] == "merger"
    # The recorded findings re-planned once — no verification-only review.
    assert len(roles["planner"].calls) == 2
    second_input = " ".join(
        c.text for m in roles["planner"].calls[1] for c in m.contents if c.type == "text")
    assert FINDINGS in second_input
    assert calls["review"] == 1
    assert len(roles["builder"].calls) == 1
    assert ("planner", "planner", "recorded_findings: " + FINDINGS) in attempt.transitions
    assert any("## Plan 1 — amended plan after verification findings" in body for body in comments)
    assert not any("Verification request — PR #42" in body for body in comments)


def test_recorded_task_state_routes_on_current_head_findings(tmp_path):
    """#417 seam: only a changes_requested sign-off for this issue
    at the verified head surfaces findings; anything else leaves
    the open PR to the reviewer."""
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso=CONFIG.deadline_iso)
    attempt = flow.ReviewAttempt(BRANCH, issue_number=7)
    attempt.target = tools.TaskPR(BRANCH, 42, HEAD)

    def decision():
        return flow.pick_next_agent(flow._recorded_task_state(attempt, config))

    assert decision()["agent"] == "reviewer"
    ledger.record("review_sign_off", pr_number=42, issue_number=7,
                  verdict="approved", head_sha=HEAD)
    assert decision()["agent"] == "reviewer"
    ledger.record("review_sign_off", pr_number=42, issue_number=7,
                  verdict="changes_requested", head_sha="b" * 40, notes=FINDINGS)
    assert decision()["agent"] == "reviewer"
    ledger.record("review_sign_off", pr_number=42, issue_number=8,
                  verdict="changes_requested", head_sha=HEAD, notes=FINDINGS)
    assert decision()["agent"] == "reviewer"
    ledger.record("review_sign_off", pr_number=42, issue_number=7,
                  verdict="changes_requested", head_sha=HEAD, notes="")
    assert decision()["agent"] == "reviewer"
    ledger.record("review_sign_off", pr_number=42, issue_number=7,
                  verdict="changes_requested", head_sha=HEAD, notes=FINDINGS)
    routed = decision()
    assert routed["agent"] == "planner"
    assert routed["findings"] == [FINDINGS]


@pytest.mark.parametrize("bad_pr", ["wrong-branch", "unresolvable"])
def test_verify_only_bad_declaration_replans(monkeypatch, tmp_path, bad_pr):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso=CONFIG.deadline_iso)
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    if bad_pr == "wrong-branch":
        monkeypatch.setattr(tools, "_pr_view",
                            Mock(return_value=_snapshot(branch="crew/task-999", armed=False)))
    else:
        monkeypatch.setattr(tools, "_pr_view",
                            Mock(side_effect=RuntimeError("PR not found")))
    monkeypatch.setattr(flow, "spent_usd", lambda: 0.0)
    attempt = flow.ReviewAttempt(BRANCH, issue_number=7)
    question = ("Files: []\nQuestion: Can the PR ship as is?\n"
                "Options: yes; no\nRecommendation: no, it needs work")
    roles = {
        "planner": FakeAgent([_text_response("Verify PR #42"),
                              _text_response(question)], name="planner"),
        "builder": Mock(), "reviewer": Mock(), "merger": Mock(),
    }
    with pytest.raises(flow.TaskStalled) as err:
        asyncio.run(flow.run_task(
            roles, "Give the auditor skill a Role header", config, review=attempt))
    assert err.value.reason == "planner_question"
    # The one replan escalates; another planner turn would be extra work.
    assert len(roles["planner"].calls) == 2
    roles["builder"].run.assert_not_called()


def test_verify_only_no_edit_retarget_rejected(monkeypatch, tmp_path):
    """#446: on an explicit no-edit request for PR #42, a planner
    verification request naming PR #43 is rejected before install —
    the target stays #42 and no review step runs against #43."""
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso=CONFIG.deadline_iso)
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=_snapshot(armed=False)))
    monkeypatch.setattr(flow, "spent_usd", lambda: 0.0)
    attempt = flow.ReviewAttempt(BRANCH, issue_number=7)
    question = ("Files: []\nQuestion: Can the PR ship as is?\n"
                "Options: yes; no\nRecommendation: no, it needs work")
    roles = {
        "planner": FakeAgent([_text_response("Verify PR #43"),
                              _text_response(question)], name="planner"),
        "builder": Mock(), "reviewer": Mock(), "merger": Mock(),
    }
    with pytest.raises(flow.TaskStalled) as err:
        asyncio.run(flow.run_task(
            roles, "Ship PR #42", config, review=attempt))
    assert err.value.reason == "planner_question"
    # Exactly one replan: the retarget rejection, then the escalation.
    assert len(roles["planner"].calls) == 2
    second_input = " ".join(
        c.text for m in roles["planner"].calls[1] for c in m.contents if c.type == "text")
    assert "PR #43" in second_input and "PR #42" in second_input
    assert attempt.target is not None and attempt.target.number == 42
    assert ("planner", "planner",
            "plan_unverified: verification request named PR #43, "
            "not the authorized no-edit PR #42") in attempt.transitions
    roles["reviewer"].run.assert_not_called()
    roles["builder"].run.assert_not_called()
