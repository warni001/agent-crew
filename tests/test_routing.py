"""Offline regressions for evidence-driven task routing."""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response


def test_missing_pr_retries_builder_without_replanning(monkeypatch, tmp_path):
    branch, head = "crew/task-278", "a" * 40
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    target = tools.TaskPR(branch, 42, head)
    events = []

    @asynccontextmanager
    async def sandbox_context(config, task_branch):
        assert task_branch == branch
        events.append("open")
        try:
            yield
        finally:
            events.append("close")

    async def approve(**kwargs):
        assert tools._review_context.get().target == target
        events.append("review")
        ledger.record("review_sign_off", pr_number=42, head_sha=head, verdict="approved")
        return _text_response("approved")

    class Roles(dict):
        open_builder = staticmethod(sandbox_context)

    planner = FakeAgent([_pair_response("Update the documentation.")])
    builder = FakeAgent([_tool_response("no PR yet"), _tool_response("pushed PR #42")])
    roles = Roles(planner=planner, builder=builder, reviewer=Mock(run=approve),
                  merger=FakeAgent([_text_response("left open")]))
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(side_effect=[flow.BuilderPRNotReady("no open task PR"), target]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))

    outputs = asyncio.run(flow.run_task(roles, "[prepare] Update docs", config,
                                        review=flow.ReviewAttempt(branch)))
    assert "left open" in str(outputs[-1])
    assert events == ["open", "review", "close"]
    assert len(planner.calls) == 1
    assert len(builder.calls) == 2
    assert builder.sessions[0] is not builder.sessions[1]
    retry = builder.calls[1]
    assert any("Update the documentation." in (m.text or "") for m in retry)
    assert any("no open task PR" in (m.text or "") for m in retry)
    for kind in ("function_call", "function_result"):
        assert sum(c.type == kind for m in retry for c in m.contents) <= 1
