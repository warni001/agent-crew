"""Offline regressions for plan and prescription comments (issue #295).

The planner is the one role whose thinking had no live, findable
artifact: the plan lived only in the log stream mid-flight and in
the settlement body after the run. Now each verified plan is posted
as a comment on the task issue (first plan, then each amended plan
labeled with what prompted it), and each audit prescription is
posted as a comment before the amended plan, so the issue reads
prescription, then amended plan. Comments fire `issue_comment`,
which the webhook never admits, so posting cannot re-queue the
task (that half is covered in tests/test_webhook.py).
"""

import asyncio
import logging
from unittest.mock import AsyncMock, Mock

import pytest

from conftest import null_audit, prescribing_audit
from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_routing import _approve, _plan, _roles
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response


def _record_comments(timeline=None):
    """Build a comment-post recorder for the router's `comment`
    parameter; return (posted bodies, record callable). When a
    timeline list is given, each post appends ("comment", body) to
    it, so a test can assert the comment landed before the builder
    ran."""
    posted: list[str] = []

    def record(repo, issue_number, body):
        posted.append(body)
        if timeline is not None:
            timeline.append(("comment", body))
        return f"https://github.com/{repo}/issues/{issue_number}#issuecomment-1"

    return posted, record


def _run(roles, task, config, review, audit=None, diagnose=None, comment=None):
    return asyncio.run(flow.run_task(roles, task, config, review=review,
                                     audit=audit, diagnose=diagnose, comment=comment))


def _roles_with_merger(planner, builder, *, reviewer):
    reply = _text_response("Prepare complete.")
    reply.messages[-1].author_name = "merger"
    return _roles(planner, builder, reviewer=reviewer, merger=FakeAgent([reply], name="merger"))


def test_first_plan_posts_comment(monkeypatch, tmp_path):
    """A run whose planner produces a first plan posts it on the
    task issue, labeled as the first plan, before the builder runs."""
    branch, head = "crew/task-295", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan())])
    builder = FakeAgent([_tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch, 295)
    roles = _roles_with_merger(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    timeline: list = []
    posted, record = _record_comments(timeline)

    async def recording_run(messages, *, session=None, **kwargs):
        timeline.append("builder")
        return await FakeAgent.run(builder, messages, session=session, **kwargs)

    builder.run = recording_run
    outputs = _run(roles, "[prepare] Do the task", config, review, comment=record)
    assert [name for name, _ in flow.agent_summaries(outputs[-1:])] == ["merger"]
    # Only the first plan posts: reject duplicate or unsolicited comments.
    assert len(posted) == 1
    # The plan comment lands before the builder's first call.
    assert timeline[0][0] == "comment" and timeline[1] == "builder"
    body = posted[0]
    assert body.startswith("## Plan 1 — first plan (builder attempt 1)\n\n")
    assert "Do the task." in body
    assert 'Files: ["crew/tools.py"]' in body


def test_audit_prescription_posts_before_amended_plan(monkeypatch, tmp_path):
    """The auditor's prescription is posted as a comment, labeled
    with the failure it audited, before the amended plan comment —
    so the issue reads prescription, then amended plan."""
    branch, head = "crew/task-295", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan()), _pair_response(_plan("Do it differently."))])
    builder = FakeAgent([_tool_response("no PR yet"), _tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch, 295)
    roles = _roles_with_merger(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(side_effect=[flow.BuilderPRNotReady("no open task PR"), target]))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    posted, record = _record_comments()
    audit = AsyncMock(side_effect=prescribing_audit(change="fix the test", owner="test"))
    outputs = _run(roles, "[prepare] Do the task", config, review, audit=audit, comment=record)
    assert [name for name, _ in flow.agent_summaries(outputs[-1:])] == ["merger"]
    assert audit.await_count == 1
    # Only the two plans and prescription post: reject duplicate or unsolicited comments.
    assert len(posted) == 3
    # The first plan posts before the builder runs; the prescription
    # posts after the builder fails, before the amended plan.
    first_plan, prescription, amended_plan = posted
    assert first_plan.startswith("## Plan 1 — first plan (builder attempt 1)\n\n")
    assert prescription.startswith("## Audit prescription — builder not_ready\n\n")
    assert "Failure audited: not_ready: no open task PR" in prescription
    assert "[pr:crew/task-295:no_pr]" in prescription
    assert "fix the test" in prescription
    assert "the test asserts a mock side effect" in prescription
    assert amended_plan.startswith("## Plan 2 — amended plan after audit (builder attempt 2)\n\n")
    assert "Do it differently." in amended_plan


def test_amended_plan_after_loop_diagnosis_posts_comment(monkeypatch, tmp_path):
    """The full chain in order: first plan, prescription, amended
    plan after audit, amended plan after loop diagnosis. The second
    builder failure repeats the first, so the loop check fires, the
    debugger turn rescues the run, and the planner re-plans with the
    diagnosis — that plan is labeled with the loop diagnosis."""
    branch, head = "crew/task-295", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan()),
                         _pair_response(_plan("Do it differently.")),
                         _pair_response(_plan("Do it a third way."))])
    builder = FakeAgent([_tool_response("no PR yet"), _tool_response("no PR yet"),
                         _tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch, 295)
    roles = _roles_with_merger(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(side_effect=[flow.BuilderPRNotReady("no open task PR"),
                                          flow.BuilderPRNotReady("no open task PR"),
                                          target]))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    posted, record = _record_comments()
    audit = AsyncMock(side_effect=prescribing_audit(change="fix the test", owner="test"))
    diagnose = AsyncMock(return_value={"title": "break the loop"})
    outputs = _run(roles, "[prepare] Do the task", config, review, audit=audit,
                   diagnose=diagnose, comment=record)
    assert [name for name, _ in flow.agent_summaries(outputs[-1:])] == ["merger"]
    assert audit.await_count == 1  # the repeat failure was caught by the loop check, not audited
    assert diagnose.await_count == 1
    # Only the three plans and prescription post: reject duplicate or unsolicited comments.
    assert len(posted) == 4
    first_plan, prescription, after_audit, after_loop = posted
    assert first_plan.startswith("## Plan 1 — first plan (builder attempt 1)\n\n")
    assert prescription.startswith("## Audit prescription — builder not_ready\n\n")
    assert after_audit.startswith("## Plan 2 — amended plan after audit (builder attempt 2)\n\n")
    assert "Do it differently." in after_audit
    assert after_loop.startswith("## Plan 3 — amended plan after loop diagnosis (builder attempt 3)\n\n")
    assert "Do it a third way." in after_loop


def test_no_issue_number_posts_nothing(monkeypatch, tmp_path):
    """One-shot and DEFAULT_TASK runs have no task issue
    (issue_number is None), so there is nothing to comment on —
    the run proceeds with no comment posted."""
    branch, head = "crew/task-295", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan())])
    builder = FakeAgent([_tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)  # issue_number is None
    roles = _roles_with_merger(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    posted, record = _record_comments()
    outputs = _run(roles, "[prepare] Do the task", config, review, comment=record)
    assert [name for name, _ in flow.agent_summaries(outputs[-1:])] == ["merger"]
    assert posted == []


def test_failed_comment_does_not_fail_run(monkeypatch, tmp_path, caplog):
    """A comment post that fails (GitHub down, network error) warns
    and the run continues — the comment is a live record, not
    load-bearing. The builder still runs and the run still settles."""
    branch, head = "crew/task-295", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan())])
    builder = FakeAgent([_tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch, 295)
    roles = _roles_with_merger(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    error = RuntimeError("injected plan-comment callback failure")

    def failing_comment(repo, issue_number, body):
        raise error

    outputs = _run(roles, "[prepare] Do the task", config, review, comment=failing_comment)
    assert [name for name, _ in flow.agent_summaries(outputs[-1:])] == ["merger"]
    assert builder.calls  # builder ran despite the comment failure
    assert any(
        record.name == flow.__name__
        and record.levelno == logging.WARNING
        and str(error) in record.getMessage()
        for record in caplog.records
    )


def test_plan_comment_body_helpers():
    """The comment bodies carry the plan number, the label, the
    attempt, and the full plan text; the prescription body carries
    the failure it audited plus the verdict and prescription."""
    body = flow.plan_comment_body(2, "amended plan after audit", 2, "Files: []\nDo it.")
    assert body.startswith("## Plan 2 — amended plan after audit (builder attempt 2)\n\n")
    assert body.endswith("Files: []\nDo it.")
    no_attempt = flow.plan_comment_body(1, "first plan", None, "Files: []\nDo it.")
    assert no_attempt.startswith("## Plan 1 — first plan\n\n")
    assert "attempt" not in no_attempt
    sig = flow.FailureSignature("builder", "crew/task-295", "builder_no_pr")
    prescription = flow.prescription_comment_body(
        "not_ready", "no open task PR", sig, "Audit verdict: the test is wrong\nPrescription (test): fix it")
    assert prescription.startswith("## Audit prescription — builder not_ready\n\n")
    assert "Failure audited: not_ready: no open task PR [builder:crew/task-295:builder_no_pr]" in prescription
    assert "Audit verdict: the test is wrong" in prescription
    assert "Prescription (test): fix it" in prescription
    no_sig = flow.prescription_comment_body("not_ready", "no open task PR", None, "Audit verdict: x")
    assert "Failure audited: not_ready: no open task PR" in no_sig
    assert "[" not in no_sig
