"""Reviewer acceptance criteria (issue #483).

```gherkin
Feature: The reviewer receives the acceptance criteria (in Gherkin)
  Scenario: A review with an issue carries its criteria
    Given a verification-only review of a PR for issue #N
    When the curated reviewer input is built
    Then it contains the issue's task/acceptance text alongside the PR number and head
  Scenario: An issue-less verification still carries criteria
    Given a verification with issue_number None
    When the curated reviewer input is built
    Then it contains the task text as the criteria, not an empty issue line
  Scenario: The reviewer still gets the verified PR, not the transcript
    Given the curated reviewer input
    When it is built
    Then it still contains the plan, the verified PR number and head, and no raw builder tool transcript
```

The criteria is the task string itself: the issue's title plus body
when there is an issue, the task text when the verification is
issue-less. Entry routing (issue #482) can send the reviewer first
with no previous response and no plan — the criteria still rides
along, because it comes from the task, not from the plan.
"""

import asyncio
from unittest.mock import AsyncMock, Mock

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_plan_comments import _roles_with_merger
from test_routing import _plan
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response
from test_verify_only import _snapshot

BRANCH = "crew/task-7"
HEAD = "a" * 40
TASK = ("Give the auditor skill a Role header\n\n"
        "The Role header is missing from skills/auditor/SKILL.md; "
        "add it and cover it with a test.")


def _joined(messages):
    return "\n".join(str(c) for m in messages for c in (m.contents or []))


def _raw_pair_count(messages):
    return sum(
        1 for m in messages for c in (m.contents or [])
        if getattr(c, "type", None) in ("function_call", "function_result"))


def _capturing_review(ledger, target, issue_number, seen):
    """A reviewer that records what it was given and approves."""
    async def review(messages=None, session=None, **kwargs):
        assert tools._review_context.get().target == target
        seen["messages"] = list(messages or [])
        ledger.record("review_sign_off", pr_number=target.number,
                      issue_number=issue_number, verdict="approved",
                      head_sha=target.head)
        return _text_response("approved")
    return review


def _verify_only_setup(monkeypatch, tmp_path, issue_number):
    """The test_verify_only scaffolding: a planner that declares
    Verify PR #42, a mocked verified PR, a merging merger."""
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    ledger.record("review_sign_off", pr_number=42, issue_number=issue_number,
                  verdict="approved", head_sha=HEAD)
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=_snapshot(armed=False)))
    monkeypatch.setattr(tools, "_run", Mock(return_value="[[]]"))
    monkeypatch.setattr(tools, "merge_pr", Mock(return_value="PR_node"))
    monkeypatch.setattr(flow, "_watch_auto_merge", AsyncMock(return_value=[]))
    return ledger, config


def test_verification_review_carries_issue_criteria(monkeypatch, tmp_path):
    """Scenario 1: verification-only review of a PR for issue #7
    carries the issue's task text alongside the PR number and head."""
    ledger, config = _verify_only_setup(monkeypatch, tmp_path, 7)
    attempt = flow.ReviewAttempt(BRANCH, issue_number=7)
    target = tools.TaskPR(BRANCH, 42, HEAD)
    seen = {}
    comments = []
    roles = {"planner": FakeAgent([_text_response("Verify PR #42")]),
             "builder": Mock(),
             "reviewer": Mock(run=_capturing_review(ledger, target, 7, seen)),
             "merger": Mock()}
    outputs = asyncio.run(flow.run_task(
        roles, TASK, config, review=attempt,
        comment=lambda repo, issue, body: comments.append(body)))
    assert "GitHub confirmed PR #42 merged" in str(outputs[-1])
    assert any("Verification request — PR #42" in body for body in comments)
    text = _joined(seen["messages"])
    assert TASK in text
    assert "Review only PR #42" in text
    assert f"at head {HEAD}" in text
    assert "Source issue: #7" in text


def test_issueless_verification_carries_task_text(monkeypatch, tmp_path):
    """Scenario 2: a verification with issue_number None carries
    the task text as the criteria, not an empty issue line."""
    ledger, config = _verify_only_setup(monkeypatch, tmp_path, None)
    attempt = flow.ReviewAttempt(BRANCH, issue_number=None)
    target = tools.TaskPR(BRANCH, 42, HEAD)
    seen = {}
    roles = {"planner": FakeAgent([_text_response("Verify PR #42")]),
             "builder": Mock(),
             "reviewer": Mock(run=_capturing_review(ledger, target, None, seen)),
             "merger": Mock()}
    outputs = asyncio.run(flow.run_task(roles, TASK, config, review=attempt))
    assert "GitHub confirmed PR #42 merged" in str(outputs[-1])
    text = _joined(seen["messages"])
    assert TASK in text
    assert "Review only PR #42" in text
    assert "Source issue" not in text


def test_builder_review_carries_criteria_without_transcript(monkeypatch, tmp_path):
    """Scenario 3: a normal builder run still carries the plan, the
    verified PR number and head, and the criteria — and no raw
    builder tool transcript."""
    target = tools.TaskPR(BRANCH, 42, HEAD)
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(BRANCH, issue_number=7)
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    seen = {}
    planner = FakeAgent([_pair_response(_plan("Add the missing Role header."))])
    builder = FakeAgent([_tool_response("pushed PR #42")])
    roles = _roles_with_merger(
        planner, builder,
        reviewer=Mock(run=_capturing_review(ledger, target, 7, seen)))
    outputs = asyncio.run(flow.run_task(
        roles, "[prepare] " + TASK, config, review=review))
    assert [name for name, _ in flow.agent_summaries(outputs)][-1] == "merger"
    text = _joined(seen["messages"])
    assert TASK in text
    assert "Add the missing Role header." in text
    assert "Review only PR #42" in text
    assert f"at head {HEAD}" in text
    assert "pushed PR #42" in text
    assert "file contents" not in text
    assert _raw_pair_count(seen["messages"]) == 0


def test_entry_routed_review_carries_criteria(monkeypatch, tmp_path):
    """Entry routing (issue #482) sends the reviewer first with no
    previous response and no plan — the criteria still rides along,
    because it comes from the task, not from the plan."""
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    monkeypatch.setattr(
        tools, "list_open_prs",
        Mock(return_value='[{"number": 42, "title": "t", "headRefName": "crew/task-7"}]'))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=_snapshot(armed=False)))
    monkeypatch.setattr(flow, "spent_usd", lambda: 0.0)
    attempt = flow.ReviewAttempt(BRANCH, issue_number=7)
    target = tools.TaskPR(BRANCH, 42, HEAD)
    seen = {}
    planner = Mock()
    builder = Mock()
    merger_reply = _text_response("Prepare complete.")
    merger_reply.messages[-1].author_name = "merger"
    roles = {"planner": planner, "builder": builder,
             "reviewer": Mock(run=_capturing_review(ledger, target, 7, seen)),
             "merger": FakeAgent([merger_reply], name="merger")}
    outputs = asyncio.run(flow.run_task(
        roles, "[prepare] " + TASK, config, review=attempt))
    assert [name for name, _ in flow.agent_summaries(outputs)][-1] == "merger"
    assert ("start", "reviewer", "verification only: PR #42") in attempt.transitions
    planner.run.assert_not_called()
    builder.run.assert_not_called()
    text = _joined(seen["messages"])
    assert TASK in text
    assert "Review only PR #42" in text
    assert f"at head {HEAD}" in text
    assert "Source issue: #7" in text
