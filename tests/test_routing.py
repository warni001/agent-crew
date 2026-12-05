"""Offline regressions for the thin routing layer (part 1).

The router is a state machine over planner, builder, reviewer,
merger. These tests assert the transitions: a builder failure
re-plans instead of blind-retrying, a denylisted grant stalls,
a vague behavior description is rejected and re-routed, a planner
question stalls, and the reviewer's verdict routes to the builder
or the planner as appropriate. The blind retry the branch built
(test_missing_pr_retries_builder_without_replanning) is out of
part 1 by design; it is replaced by these.
"""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from conftest import null_audit, prescribing_audit
from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response


_BEHAVIOR = (
    "\nBehavior:\n"
    "- Given the repo at main, When the crew runs the task, Then 1 PR is opened.\n"
    "- Given a failing test, When the builder runs the suite, Then the failure is reported, not hidden.\n"
    "Negative:\n"
    "- Given no open PR, When the reviewer runs, Then 0 reviews are recorded."
)


def _plan(text="Do the task.", grants=None, question=None):
    plan = f'Files: ["crew/tools.py"]\n{text}'
    if grants is not None:
        plan += f"\nGrants: {grants!r}".replace("'", '"')
    if question is not None:
        plan += (f"\nQuestion: {question}\n"
                 "Options: do it; skip it\n"
                 "Recommendation: do it, because it is the task")
    return plan + _BEHAVIOR


def _blocked_response(text="builder was blocked"):
    blocked = Mock()
    blocked.type = "function_result"
    blocked.call_id = "call-1"
    blocked.result = "Command rejected by policy: node is not allowed"
    call = Mock()
    call.type = "function_call"
    call.call_id = "call-1"
    call.name = "run_shell"
    call.arguments = "node --version"
    response = _tool_response(text)
    response.messages[0].contents = [call, blocked]
    return response


def _roles(planner, builder, reviewer=None, merger=None, opener=None):
    class Roles(dict):
        open_builder = staticmethod(opener or _no_opener)
    return Roles(planner=planner, builder=builder,
                 reviewer=reviewer or FakeAgent([_text_response("no review")]),
                 merger=merger or FakeAgent([_text_response("left open")]))


@asynccontextmanager
async def _no_opener(config, task_branch, grants=None):
    yield


def _approve(ledger, target):
    async def approve(**kwargs):
        assert tools._review_context.get().target == target
        ledger.record("review_sign_off", pr_number=target.number, head_sha=target.head, verdict="approved")
        return _text_response("approved")
    return approve


def test_builder_no_pr_replans_with_new_plan(monkeypatch, tmp_path):
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan()), _pair_response(_plan("Do it differently."))])
    builder = FakeAgent([_tool_response("no PR yet"), _tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(side_effect=[flow.BuilderPRNotReady("no open task PR"), target]))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    outputs = asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review,
                                        audit=null_audit))
    assert "left open" in str(outputs[-1])
    assert len(planner.calls) == 2
    assert len(builder.calls) == 2
    retry = builder.calls[1]
    assert any("Do it differently." in (m.text or "") for m in retry)
    # The delivery error goes to the planner's re-plan input, not the
    # builder: the planner consumes it and produces a new plan.
    assert any("no open task PR" in (m.text or "") for m in planner.calls[1])
    assert ("builder", "planner", "builder_not_ready: no open task PR") in review.transitions
    assert ("planner", "builder", "plan verified") in review.transitions


def test_builder_no_action_replans(monkeypatch, tmp_path):
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan()), _pair_response(_plan("Do it differently."))])
    builder = FakeAgent([_text_response("I did nothing."), _tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    outputs = asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review,
                                        audit=null_audit))
    assert "left open" in str(outputs[-1])
    assert len(planner.calls) == 2
    assert len(builder.calls) == 2
    assert ("builder", "planner", "builder_no_action: Builder made no tool calls.") in review.transitions


def test_tool_blocked_replans_with_grant(monkeypatch, tmp_path):
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    granted = []

    @asynccontextmanager
    async def opener(config, task_branch, grants=None):
        granted.append(("open", list(grants or [])))
        class FakeWorker:
            def check(self):
                return None

            async def call(self, name, args):
                if "patterns" in args:
                    granted.append((name, args["patterns"]))
                return {"ok": True, "text": "a" * 40}
        flow._ACTIVE.set(FakeWorker())
        try:
            yield
        finally:
            flow._ACTIVE.set(None)

    planner = FakeAgent([
        _pair_response(_plan()),
        _pair_response(_plan("Do it differently.", grants=["npm_install"])),
    ])
    builder = FakeAgent([_blocked_response(), _tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder, reviewer=Mock(run=_approve(ledger, target)), opener=opener)
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    outputs = asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review,
                                        audit=null_audit))
    assert "left open" in str(outputs[-1])
    assert len(builder.calls) == 2
    assert ("set_grants", [r"^npm (install|ci)\b"]) in granted
    assert any(t[0] == "builder" and t[1] == "planner" and "tool_blocked" in t[2]
               for t in review.transitions)


def _denied_response(name, arguments, result, call_id="call-1"):
    """A builder response whose one tool call was denied by the shell policy (#298)."""
    call = Mock()
    call.type = "function_call"
    call.call_id = call_id
    call.name = name
    call.arguments = arguments
    denied = Mock()
    denied.type = "function_result"
    denied.call_id = call_id
    denied.result = result
    response = _tool_response("builder was blocked")
    response.messages[0].contents = [call, denied]
    return response


def test_tool_blocked_names_denied_shell_command():
    """#298: a run_shell denial names the exact command in the detail."""
    response = _denied_response(
        "run_shell",
        '{"command": "grep -r \'TODO\' crew"}',
        "Command rejected by policy: command does not match allowlist",
    )
    name, detail = flow._tool_blocked(response)
    assert name == "run_shell"
    assert "denied command: grep -r 'TODO' crew" in detail
    assert "Command rejected by policy: command does not match allowlist" in detail


def test_tool_blocked_extracts_command_from_dict_repr_args():
    """#298: the command is extracted when arguments arrive as a Python-literal dict."""
    response = _denied_response(
        "run_shell",
        "{'command': 'node --version'}",
        "Command rejected by policy: command does not match allowlist",
    )
    name, detail = flow._tool_blocked(response)
    assert name == "run_shell"
    assert "denied command: node --version" in detail


def test_tool_blocked_notes_mismatch_for_non_shell_tool():
    """#298: a shell-policy error on a non-shell tool notes the mismatch (#289 pattern).

    The #289 denial was recorded against `read_file` — an RPC tool
    that cannot produce a shell-policy error — because the builder
    had made several tool calls in one turn. The detail must not
    present that tool as the denied thing.
    """
    response = _denied_response(
        "read_file",
        '{"path": "crew/orchestration.py"}',
        "Command rejected by policy: command does not match allowlist",
    )
    name, detail = flow._tool_blocked(response)
    assert name == "read_file"
    assert "mismatch" in detail
    # The raw result rides along, so the evidence is self-contained.
    assert "Command rejected by policy: command does not match allowlist" in detail


def test_tool_blocked_detail_stays_bounded_and_redacted():
    """#298: a long raw result is bounded at 4 KB and secrets-redacted."""
    secret = "ghp_" + "x" * 36
    long_result = "Command rejected by policy: " + secret + " " + "x" * 10_000
    response = _denied_response(
        "run_shell",
        '{"command": "grep -r foo crew"}',
        long_result,
    )
    _, detail = flow._tool_blocked(response)
    assert "denied command: grep -r foo crew" in detail
    assert "…[truncated]" in detail
    assert secret not in detail
    assert "<redacted>" in detail
    # The whole detail is bounded at 4 KB (the reason is raw text
    # from the result and can quote the denied command, so it is
    # bounded and redacted with the rest, not just the excerpt).
    assert len(detail.encode("utf-8")) <= 4096


def test_denylisted_grant_stalls_grant_denied(monkeypatch, tmp_path):
    branch = "crew/task-278"
    # env is a denylisted capability name, so it is not a grant the
    # planner may add — it is refused at validation. (The denylist
    # patterns for env/printenv/credentials have no grant name at
    # all; the refusal here is the unknown-capability path.)
    planner = FakeAgent([_pair_response(_plan(grants=["env"]))])
    builder = FakeAgent([])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder)
    with pytest.raises(flow.TaskStalled) as excinfo:
        asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review))
    assert excinfo.value.reason == "grant_denied"
    assert "env" in str(excinfo.value)
    assert len(builder.calls) == 0


def test_planner_question_stalls_planner_question(monkeypatch, tmp_path):
    branch = "crew/task-278"
    planner = FakeAgent([_pair_response(_plan(question="Which approach?"))])
    builder = FakeAgent([])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder)
    with pytest.raises(flow.TaskStalled) as excinfo:
        asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review))
    assert excinfo.value.reason == "planner_question"
    assert "Which approach?" in str(excinfo.value)
    assert "Options: do it; skip it" in str(excinfo.value)
    assert "Recommendation: do it" in str(excinfo.value)
    assert len(builder.calls) == 0


def test_vague_behavior_replans(monkeypatch, tmp_path):
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    vague = 'Files: ["crew/tools.py"]\nHandles failures gracefully.'
    # _pair_response appends a valid Behavior section, so the
    # vague text must go through _text_response to reach the
    # gate without one.
    planner = FakeAgent([_text_response(vague), _pair_response(_plan())])
    builder = FakeAgent([_tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    outputs = asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review))
    assert "left open" in str(outputs[-1])
    assert len(planner.calls) == 2
    assert len(builder.calls) == 1
    assert any(t[0] == "planner" and t[1] == "planner" and "plan_unverified" in t[2]
               for t in review.transitions)


def test_reviewer_changes_requested_repairs_then_reviews(monkeypatch, tmp_path):
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan())])
    builder = FakeAgent([_tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)

    async def reject_then_approve(**kwargs):
        if not getattr(reject_then_approve, "called", False):
            reject_then_approve.called = True
            ledger.record("review_sign_off", pr_number=42, head_sha=head, verdict="changes_requested", notes="fix the test")
            return _text_response("changes requested")
        ledger.record("review_sign_off", pr_number=42, head_sha=head, verdict="approved")
        return _text_response("approved")

    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(flow, "_repair_pr", AsyncMock(return_value=_tool_response("repaired")))
    roles = _roles(planner, builder, reviewer=Mock(run=reject_then_approve))
    outputs = asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review))
    assert "left open" in str(outputs[-1])
    assert ("reviewer", "builder", "changes_requested: repair") in review.transitions
    assert len(builder.calls) == 1


def test_reviewer_plan_fault_replans(monkeypatch, tmp_path):
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan()), _pair_response(_plan("Do it differently."))])
    builder = FakeAgent([_tool_response("pushed PR #42"), _tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)

    async def reject_plan_then_approve(**kwargs):
        if not getattr(reject_plan_then_approve, "called", False):
            reject_plan_then_approve.called = True
            ledger.record("review_sign_off", pr_number=42, head_sha=head,
                          verdict="changes_requested", notes="Plan fault: wrong files")
            return _text_response("Plan fault: wrong files")
        ledger.record("review_sign_off", pr_number=42, head_sha=head, verdict="approved")
        return _text_response("approved")

    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    roles = _roles(planner, builder, reviewer=Mock(run=reject_plan_then_approve))
    outputs = asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review))
    assert "left open" in str(outputs[-1])
    assert len(planner.calls) == 2
    assert len(builder.calls) == 2
    assert any(t[0] == "reviewer" and t[1] == "planner" and "plan_fault" in t[2]
               for t in review.transitions)


def test_cap_exceeded_stall_names_cap_and_node(monkeypatch, tmp_path):
    branch = "crew/task-278"
    planner = FakeAgent([_pair_response(_plan())])
    builder = FakeAgent([])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder)

    def raise_cost(*args, **kwargs):
        raise flow.TaskLimitExceeded("task_cost_limit", "task cost limit $3.00 reached")

    monkeypatch.setattr(flow, "_check_delivery_limits", raise_cost)
    with pytest.raises(flow.TaskStalled) as excinfo:
        asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review))
    assert excinfo.value.reason == "task_cap_exceeded"
    assert "task_cost_limit" in str(excinfo.value)
    assert "Node: planner" in str(excinfo.value)


# ---------------------------------------------------------------------------
# Part 2: loop detection, audit turn, reshaped retry, attempt bound
# ---------------------------------------------------------------------------

def test_loop_detection_stalls_on_repeated_failure(monkeypatch, tmp_path):
    """The same (transition, failure) pair firing a second time stalls
    as a loop instead of burning to the caps: the builder fails to
    deliver a PR twice with the same signature, so the run stalls
    with the pattern and transition history attached. The audit is
    only called for the first failure — the loop check runs first,
    so no audit call is spent on a failure already known to repeat."""
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan()), _pair_response(_plan("Do it differently."))])
    builder = FakeAgent([_tool_response("pushed PR #42"), _tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(side_effect=[flow.BuilderPRNotReady("no open task PR"),
                                          flow.BuilderPRNotReady("no open task PR")]))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    audit = AsyncMock(return_value=None)
    with pytest.raises(flow.TaskStalled) as stalled:
        asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review,
                                  audit=audit))
    assert stalled.value.reason == "task_loop_detected"
    assert "Loop detected" in str(stalled.value)
    assert "no_pr" in str(stalled.value)
    assert "builder -> planner" in str(stalled.value)
    assert len(builder.calls) == 2
    # The audit ran once (the first failure); the second failure was
    # recognised as a repeat before any audit call.
    assert audit.await_count == 1


def test_loop_detection_ignores_different_failures(monkeypatch, tmp_path):
    """A run that fails a different way each time is not a loop: the
    builder fails with no_pr, then with pr_no_changes — different
    codes, different signatures — so the router re-plans again and
    the third attempt succeeds."""
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan()),
                         _pair_response(_plan("Do it differently.")),
                         _pair_response(_plan("Do it a third way."))])
    builder = FakeAgent([_tool_response("pushed PR #42"), _tool_response("pushed PR #42"),
                         _tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(side_effect=[flow.BuilderPRNotReady("no open task PR"),
                                          flow.BuilderPRNotReady("No task commit"),
                                          target]))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    outputs = asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review,
                                        audit=null_audit))
    assert "left open" in str(outputs[-1])
    assert len(builder.calls) == 3
    assert len(planner.calls) == 3


def test_unclassified_failures_do_not_loop(monkeypatch, tmp_path):
    """Two failures the router cannot classify do not stall as a
    loop: `unclassified` never matches anything, including another
    `unclassified`, so the router re-plans instead of killing a run
    that could still succeed. (The plan gate is forced to emit an
    unclassified problem here; the planner then produces a valid
    plan on its third reply, so the run proceeds — the part 1
    escape hatch, a question, is not needed because the plan
    eventually verifies.)"""
    branch = "crew/task-278"
    problem = flow.PlanProblem("Files list could not be read", code="unclassified", target="Files")
    planner = FakeAgent([_pair_response(_plan()), _pair_response(_plan("Do it differently.")),
                         _pair_response(_plan("Do it a third way."))])
    builder = FakeAgent([_tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder)
    monkeypatch.setattr(flow, "_plan_read_problem",
                        Mock(side_effect=[problem, problem, None]))
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(return_value=tools.TaskPR(branch, 42, "a" * 40)))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    outputs = asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review,
                                        audit=null_audit))
    assert len(planner.calls) == 3
    assert len(builder.calls) == 1
    assert "left open" in str(outputs[-1])


def test_audit_message_reaches_planner_before_retry(monkeypatch, tmp_path):
    """The reshaped retry: the builder fails, the router invokes the
    audit turn first, the audit's verdict plus prescription reaches
    the planner as its next input, the planner folds it into a new
    (amended) plan, and the builder retries with the amended plan —
    not the original."""
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan()), _pair_response(_plan("Do it differently."))])
    builder = FakeAgent([_tool_response("no PR yet"), _tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(side_effect=[flow.BuilderPRNotReady("no open task PR"), target]))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    audit = AsyncMock(side_effect=prescribing_audit(change="fix the test", owner="test"))
    outputs = asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review,
                                        audit=audit))
    assert "left open" in str(outputs[-1])
    assert len(builder.calls) == 2
    assert audit.await_count == 1
    # The audit's prescription is in the planner's re-plan input, and
    # the builder's retry carries the amended plan, not the original.
    replan_text = "\n".join(m.text or "" for m in planner.calls[1])
    assert "fix the test" in replan_text
    assert "the test asserts a mock side effect" in replan_text
    assert any("Do it differently." in (m.text or "") for m in builder.calls[1])
    assert ("builder", "planner", "builder_not_ready: no open task PR") in review.transitions


def test_no_audit_means_no_builder_retry(monkeypatch, tmp_path):
    """A retry that has not been through an audit is not a retry —
    it is a repeat, and the router does not do it. With no audit
    function, a builder failure stalls instead of re-running the
    builder with the same plan and no new information."""
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan()), _pair_response(_plan("Do it differently."))])
    builder = FakeAgent([_tool_response("no PR yet"), _tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(side_effect=[flow.BuilderPRNotReady("no open task PR"), target]))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    with pytest.raises(flow.TaskStalled) as stalled:
        asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review))
    assert stalled.value.reason == "builder_no_pr"
    assert len(builder.calls) == 1
    assert len(planner.calls) == 1


def test_builder_attempt_bound_is_three(monkeypatch, tmp_path):
    """The builder is invoked at most 3 times per task — first
    attempt plus up to 2 retries, each preceded by an audit and a
    planner re-plan. Three failures with different signatures do not
    loop, so the bound is what stops the run: after the 3rd
    attempt the run stalls and the builder is never called again."""
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan()),
                         _pair_response(_plan("Do it differently.")),
                         _pair_response(_plan("Do it a third way."))])
    builder = FakeAgent([_tool_response("pushed PR #42"), _tool_response("pushed PR #42"),
                         _blocked_response()])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(side_effect=[flow.BuilderPRNotReady("no open task PR"),
                                          flow.BuilderPRNotReady("No task commit"),
                                          target]))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    audit = AsyncMock(return_value=None)
    with pytest.raises(flow.TaskStalled) as stalled:
        asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review,
                                  audit=audit))
    assert stalled.value.reason == "builder_failed"
    assert len(builder.calls) == 3
    assert len(planner.calls) == 3
    # The audit ran for the first two failures; the third failure
    # hit the attempt bound before any audit call.
    assert audit.await_count == 2


def test_reviewer_same_finding_on_re_review_is_a_loop(monkeypatch, tmp_path):
    """The same finding text raised again on re-review after a repair
    round is `review_findings_unresolved`, and the second identical
    rejection stalls the run as a loop — the repair did not resolve
    it, and the run is going around the loop instead of making
    progress."""
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan())])
    builder = FakeAgent([_tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)

    async def reject_twice(**kwargs):
        ledger.record("review_sign_off", pr_number=42, head_sha=head,
                      verdict="changes_requested", notes="fix the test")
        return _text_response("changes requested: fix the test")

    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(flow, "_repair_pr", AsyncMock(return_value=_tool_response("repaired")))
    roles = _roles(planner, builder, reviewer=Mock(run=reject_twice))
    with pytest.raises(flow.TaskStalled) as stalled:
        asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review,
                                  audit=null_audit))
    assert stalled.value.reason == "task_loop_detected"
    assert "review_findings_unresolved" in str(stalled.value)
    assert "reviewer -> builder" in str(stalled.value)
