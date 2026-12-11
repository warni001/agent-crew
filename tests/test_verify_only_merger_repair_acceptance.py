"""Merger repair in verification-only mode opens the builder sandbox (issue #484).

```gherkin
Feature: Verification-only merger repair opens the builder sandbox
  Scenario: Ship blockers after a verification-only approval repair through a sandbox
    Given a verification-only run whose PR is approved, then hits ship blockers
    When the merger's repair round runs
    Then the sandbox is opened, a builder session is created, and the repair updates the same PR
  Scenario: A no-edit ship with blockers still never opens a sandbox
    Given a no-edit ship request whose PR has blockers
    When the merger runs
    Then the run stalls pr_blocked and no sandbox is opened
  Scenario: The normal builder path is unchanged
    Given a run where the builder node already ran
    When the merger's repair round runs
    Then it reuses the existing builder session and sandbox
```

In verification-only mode the builder node never runs, so the
merger's repair round used to call `_repair_pr` with
`builder_session` None and no sandbox open — every builder tool
raised `SandboxUnavailable`. The fix opens the sandbox the way the
builder node does, only when the repair needs it. A no-edit ship
never reaches the repair: `_ship_once` stalls `pr_blocked` first.
"""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_plan_comments import _record_comments
from test_routing import _plan, _roles
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response
from test_verify_only import _snapshot

BRANCH = "crew/task-484"
HEAD = "a" * 40
NEW = "b" * 40
REPO = tools.ALLOWED_REPO


def _recording_opener(calls):
    """An `open_builder` that records each sandbox opening."""
    @asynccontextmanager
    async def opener(config, task_branch):
        calls.append(task_branch)
        yield
    return opener


def _approving_reviewer(ledger, attempt):
    """Record an approved sign-off for the PR head at review time."""
    async def review(messages, *, session):
        ledger.record("review_sign_off", pr_number=attempt.target.number,
                      issue_number=attempt.issue_number, verdict="approved",
                      head_sha=attempt.target.head)
        return _text_response("approved")
    return review


def _setup(monkeypatch, tmp_path, *, findings):
    """Common mocks for a run that reaches the merger ship path.

    `findings` is the `_ship_findings` side effect: the first
    `_ship_once` sees the first entry, the second the next one.
    """
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=_snapshot(armed=False, branch=BRANCH)))
    monkeypatch.setattr(tools, "_armable_pr", Mock(return_value=_snapshot(armed=False, branch=BRANCH)))
    monkeypatch.setattr(tools, "_ship_findings", Mock(side_effect=findings))
    monkeypatch.setattr(tools, "merge_pr", Mock(return_value="PR_node"))
    monkeypatch.setattr(flow, "_watch_auto_merge", AsyncMock(return_value=[]))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(flow, "spent_usd", lambda: 0.0)
    return ledger, config


def _run(roles, task, config, review, comment):
    return asyncio.run(flow.run_task(roles, task, config, review=review, comment=comment))


def test_verify_only_merger_repair_opens_sandbox(monkeypatch, tmp_path):
    """Verification-only approval, then ship blockers: the merger
    repair opens the sandbox and creates a session, and the repair
    updates the same PR. The builder node never ran."""
    ledger, config = _setup(monkeypatch, tmp_path, findings=[["High: fix this"], []])
    attempt = flow.ReviewAttempt(BRANCH, issue_number=484)
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(return_value=tools.TaskPR(BRANCH, 42, NEW)))
    builder = FakeAgent([_tool_response("updated PR #42")], name="builder")
    openings = []
    roles = _roles(FakeAgent([_text_response("Verify PR #42 — Do the task")]),
                   builder, reviewer=Mock(run=_approving_reviewer(ledger, attempt)),
                   merger=FakeAgent([_text_response("left open")], name="merger"),
                   opener=_recording_opener(openings))
    posted, record = _record_comments()
    outputs = _run(roles, "Do the task", config, attempt, record)
    assert "GitHub confirmed PR #42 merged" in str(outputs[-1])
    # The sandbox was opened exactly once, by the merger repair.
    assert openings == [BRANCH]
    # One builder turn, the repair — with a session the merger created.
    assert len(builder.sessions) == 1
    assert builder.sessions[0] is not None
    assert "Repair PR #42" in builder.calls[0][0].text
    assert ("merger", "builder", "ship findings: High: fix this") in attempt.transitions


def test_no_edit_ship_blockers_stall_without_sandbox(monkeypatch, tmp_path):
    """A no-edit ship whose PR has blockers stalls `pr_blocked`
    and never opens a sandbox or creates a builder session."""
    ledger, config = _setup(monkeypatch, tmp_path, findings=[["CI FAILURE: test"]])
    attempt = flow.ReviewAttempt(BRANCH, issue_number=484)
    builder = FakeAgent([], name="builder")
    openings = []
    roles = _roles(FakeAgent([_text_response("Files: []\nReview and ship the existing PR.")]),
                   builder, reviewer=Mock(run=_approving_reviewer(ledger, attempt)),
                   merger=FakeAgent([_text_response("left open")], name="merger"),
                   opener=_recording_opener(openings))
    posted, record = _record_comments()
    with pytest.raises(flow.TaskStalled) as excinfo:
        _run(roles, "[ship] Merge PR #42", config, attempt, record)
    assert excinfo.value.reason == "pr_blocked"
    assert openings == []
    assert builder.sessions == []
    assert builder.calls == []


def test_normal_builder_path_reuses_session_and_sandbox(monkeypatch, tmp_path):
    """The builder node ran, so the merger repair reuses its
    session and sandbox instead of opening another one."""
    ledger, config = _setup(monkeypatch, tmp_path, findings=[["High: fix this"], []])
    attempt = flow.ReviewAttempt(BRANCH, issue_number=484)
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(side_effect=[tools.TaskPR(BRANCH, 42, HEAD),
                                          tools.TaskPR(BRANCH, 42, NEW)]))
    builder = FakeAgent([_tool_response("pushed PR #42"),
                         _tool_response("updated PR #42")], name="builder")
    openings = []
    roles = _roles(FakeAgent([_pair_response(_plan())]),
                   builder, reviewer=Mock(run=_approving_reviewer(ledger, attempt)),
                   merger=FakeAgent([_text_response("left open")], name="merger"),
                   opener=_recording_opener(openings))
    posted, record = _record_comments()
    outputs = _run(roles, "Do the task", config, attempt, record)
    assert "GitHub confirmed PR #42 merged" in str(outputs[-1])
    # Opened once, by the builder node — the merger repair did not
    # open a second sandbox.
    assert openings == [BRANCH]
    # Both builder turns ran on the same session.
    assert len(builder.sessions) == 2
    assert builder.sessions[0] is builder.sessions[1]
    assert "Repair PR #42" in builder.calls[1][0].text
