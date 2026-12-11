"""Plan-gate rejection visibility (issue #459).

```gherkin
Feature: Plan-gate rejection visibility
  Scenario: A rejected plan leaves a trace
    Given the plan gate rejects a plan
    When the planner posts the amended plan
    Then the issue thread or the ledger shows the rejected plan's code, target, and detail
    And the amended plan states what changed from the rejected one
  Scenario: Repeated rejections are distinguishable
    Given two gate rejections in one run
    When the run settles
    Then each rejection is recorded separately with its own reason
```

The rejected plan itself is never posted — only the amended plan
is. So the trace is twofold: a `plan_gate_rejection` ledger row
for every rejection (code, target, detail, rejection number), and
the reason carried into the amended plan's comment, which states
what the amended plan replaces.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, Mock

import pytest

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_plan_comments import _record_comments, _roles_with_merger
from test_routing import _approve, _plan
from test_sequential import FakeAgent, _pair_response, _tool_response

BRANCH = "crew/task-459"
HEAD = "a" * 40


def _rejected_plan(text):
    """A pair response whose final text is `text` — the same
    read_file call+result as a valid plan, so the gate reaches the
    Behavior/Files checks instead of failing on the read."""
    response = _pair_response()
    response.messages[-1].contents[0].text = text
    return response


def _no_behavior_plan():
    return _rejected_plan('Files: ["crew/roles.py"]\nDo the task.')


def _empty_files_plan():
    from test_sequential import _BEHAVIOR
    return _rejected_plan(_BEHAVIOR.strip() + '\nFiles: []\nDo the task.')


def _run(roles, task, config, review, comment):
    return asyncio.run(flow.run_task(roles, task, config, review=review, comment=comment))


def _setup(monkeypatch, tmp_path):
    target = tools.TaskPR(BRANCH, 42, HEAD)
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(BRANCH, 459)
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    return target, ledger, config, review


def _rejection_rows(ledger):
    return [row for row in ledger.entries() if row.get("event") == "plan_gate_rejection"]


def test_rejected_plan_leaves_a_trace(monkeypatch, tmp_path):
    """One gate rejection: the ledger holds the reason and the
    amended plan comment states what it replaces. The rejected
    plan itself is never posted."""
    target, ledger, config, review = _setup(monkeypatch, tmp_path)
    planner = FakeAgent([_no_behavior_plan(), _pair_response(_plan())])
    builder = FakeAgent([_tool_response("pushed PR #42")])
    roles = _roles_with_merger(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    posted, record = _record_comments()
    outputs = _run(roles, "[prepare] Do the task", config, review, record)
    assert [name for name, _ in flow.agent_summaries(outputs[-1:])] == ["merger"]
    # Only the amended plan posts: the rejected plan never did.
    assert len(posted) == 1
    body = posted[0]
    assert body.startswith("## Plan 1 — amended plan after plan gate rejection (builder attempt 1)\n\n")
    assert "Rejected plan — plan_incomplete [Behavior]: " in body
    assert "missing Gherkin Scenario blocks with Given, When, and Then steps." in body
    assert "Do the task." in body
    rows = _rejection_rows(ledger)
    assert len(rows) == 1
    row = rows[0]
    assert row["issue_number"] == 459
    assert (row["code"], row["target"]) == ("plan_incomplete", "Behavior")
    assert "missing Gherkin Scenario blocks" in row["detail"]
    assert row["rejection_number"] == 1


def test_repeated_rejections_are_distinguishable(monkeypatch, tmp_path):
    """Two gate rejections with different signatures: each gets
    its own ledger row with its own reason, and the amended plan
    carries the latest rejection's reason."""
    target, ledger, config, review = _setup(monkeypatch, tmp_path)
    planner = FakeAgent([_no_behavior_plan(), _empty_files_plan(), _pair_response(_plan())])
    builder = FakeAgent([_tool_response("pushed PR #42")])
    roles = _roles_with_merger(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    posted, record = _record_comments()
    outputs = _run(roles, "[prepare] Do the task", config, review, record)
    assert [name for name, _ in flow.agent_summaries(outputs[-1:])] == ["merger"]
    assert len(posted) == 1
    body = posted[0]
    assert body.startswith("## Plan 1 — amended plan after plan gate rejection (builder attempt 1)\n\n")
    # The amended plan carries the latest rejection (empty Files),
    # not the first one.
    assert "Rejected plan — plan_no_files [Files]: " in body
    assert "Files list must contain the paths to change." in body
    rows = _rejection_rows(ledger)
    assert len(rows) == 2
    first, second = rows
    assert (first["rejection_number"], second["rejection_number"]) == (1, 2)
    assert (first["code"], first["target"]) == ("plan_incomplete", "Behavior")
    assert (second["code"], second["target"]) == ("plan_no_files", "Files")
    assert first["detail"] != second["detail"]


def test_repeated_same_rejection_still_records_both(monkeypatch, tmp_path):
    """Two rejections with the same signature: the second one
    loop-stalls the run instead of re-planning — but both
    rejections are recorded first, so the trace survives the
    stall."""
    target, ledger, config, review = _setup(monkeypatch, tmp_path)
    planner = FakeAgent([_no_behavior_plan(), _no_behavior_plan()])
    builder = FakeAgent([_tool_response("pushed PR #42")])
    roles = _roles_with_merger(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    posted, record = _record_comments()
    with pytest.raises(flow.TaskStalled) as excinfo:
        _run(roles, "[prepare] Do the task", config, review, record)
    assert excinfo.value.reason == "task_loop_detected"
    # No amended plan posted — the run stalled — but both
    # rejections are in the ledger, separately.
    assert posted == []
    rows = _rejection_rows(ledger)
    assert len(rows) == 2
    assert [row["rejection_number"] for row in rows] == [1, 2]
    assert all(row["code"] == "plan_incomplete" and row["target"] == "Behavior" for row in rows)


def test_ledger_write_failure_does_not_kill_run(monkeypatch, caplog):
    """The rejection row is visibility, not settlement: a failed
    ledger write is logged and the run continues — the amended
    plan comment still carries the reason."""
    def failing_ledger(path=None):
        failing = Mock()
        failing.record.side_effect = RuntimeError("injected ledger failure")
        return failing

    monkeypatch.setattr(flow, "review_ledger", failing_ledger)
    problem = flow.PlanProblem("Behavior: missing Gherkin Scenario blocks.",
                               "plan_incomplete", "Behavior")
    with caplog.at_level(logging.WARNING):
        flow._record_plan_gate_rejection(Mock(), 459, problem, 1)
    assert any(record.levelno == logging.WARNING
               and "plan-gate rejection ledger row failed" in record.getMessage()
               and "injected ledger failure" in record.getMessage()
               for record in caplog.records)
