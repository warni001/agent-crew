"""Merger repair failure replans (issue #468).

A RuntimeError out of _repair_pr on any repair path must re-route the
planner with the repair evidence. The merger ship-findings path passed
three arguments to the two-parameter replan_after_repair, so a real
RuntimeError there raised TypeError instead of re-planning.
"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_sequential import FakeAgent, _text_response, _tool_response

BRANCH = "crew/task-7"
HEAD = "a" * 40
CONFIG = CrewConfig(deadline_iso="2099-01-01T00:00:00+00:00")


def _call_text(call):
    return "\n".join(
        getattr(content, "text", "") or ""
        for message in call for content in message.contents
    )


def _config(tmp_path):
    return CrewConfig(ledger_path=str(tmp_path / "ledger.jsonl"), deadline_iso=CONFIG.deadline_iso)


def _roles():
    return {
        "planner": FakeAgent([_text_response("plan"), _text_response("plan")], name="planner"),
        "builder": FakeAgent([_tool_response("updated PR #42"), _tool_response("updated PR #42")],
                             name="builder"),
        "reviewer": FakeAgent([_text_response("done"), _text_response("done")], name="reviewer"),
        "merger": FakeAgent([_text_response("done")], name="merger"),
    }


def _base_monkeypatch(monkeypatch, repair_error):
    monkeypatch.setattr(flow, "_plan_read_problem", lambda response: None)
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        lambda repo, branch: tools.TaskPR(branch, 42, HEAD))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(flow, "_repair_pr", AsyncMock(side_effect=RuntimeError(repair_error)))


def test_merger_ship_findings_repair_runtime_error_replans(monkeypatch, tmp_path):
    monkeypatch.setattr(flow, "_ship_once", AsyncMock(return_value=("repair", ["High: fix this"])))
    _base_monkeypatch(monkeypatch, "repair boom")
    roles = _roles()
    with pytest.raises(RuntimeError, match="still has blockers after one repair"):
        asyncio.run(flow.run_task(roles, "Prepare and ship a PR", _config(tmp_path)))
    # The planner was re-routed with the repair evidence, not a TypeError:
    # the run came back through planner, builder, and reviewer, and only
    # then hit the one-repair cap at the merger.
    assert len(roles["planner"].calls) == 2
    assert "PR repair failed: repair boom" in _call_text(roles["planner"].calls[1])


def test_builder_post_check_repair_runtime_error_replans(monkeypatch, tmp_path):
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=["CI FAILURE: test"]))
    _base_monkeypatch(monkeypatch, "check repair boom")
    roles = _roles()
    review = flow.ReviewAttempt(BRANCH, issue_number=7)
    outputs = asyncio.run(flow.run_task(roles, "[prepare] Fix the thing", _config(tmp_path),
                                        review=review))
    assert outputs
    assert len(roles["planner"].calls) == 2
    assert "PR repair failed: check repair boom" in _call_text(roles["planner"].calls[1])


def test_reviewer_repair_runtime_error_replans(monkeypatch, tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    _base_monkeypatch(monkeypatch, "review repair boom")

    async def record_review(**kwargs):
        head = tools._review_context.get().target.head
        ledger.record("review_sign_off", pr_number=42, verdict="changes_requested", head_sha=head)
        return _text_response("changes requested")

    roles = _roles()
    roles["reviewer"] = Mock(run=record_review)
    outputs = asyncio.run(flow.run_task(roles, "Fix the thing", _config(tmp_path)))
    assert outputs
    assert len(roles["planner"].calls) == 2
    assert "PR repair failed: review repair boom" in _call_text(roles["planner"].calls[1])
