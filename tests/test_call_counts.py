"""Call counting with categorization: model calls by role, tool
invocations by tool name, recorded per attempt in the ledger.

Count-only: nothing enforces a limit from these counts, so the
tests assert recording, not gating.
"""

from __future__ import annotations

from unittest import mock

import pytest
from agent_framework import AgentResponse

from conftest import require_crew
from test_main_loop import _record_sign_off, _snapshot, make_config, make_ledger
from test_table_ledger import _tool_exchange

SOL_USAGE = {"input_token_count": 1000, "output_token_count": 100}


@pytest.fixture
def spend_mod():
    return require_crew("spend")


@pytest.fixture
def flow_mod():
    return require_crew("orchestration")


@pytest.fixture
def ledger_mod():
    return require_crew("ledger")


@pytest.fixture
def main_mod():
    return require_crew("__main__")


@pytest.fixture
def config_mod():
    return require_crew("config")


@pytest.fixture(autouse=True)
def clean_counts(spend_mod):
    """Fresh counters and tracker per test; nothing leaks into the
    next test in this thread."""
    spend_mod.reset_call_counts()
    spend_mod.reset_spend()
    spend_mod.TRACKER.on_milestone = None
    yield
    spend_mod.reset_call_counts()
    spend_mod.reset_spend()
    spend_mod.TRACKER.on_milestone = None


def test_model_calls_counted_by_role(spend_mod):
    tracker = spend_mod.TRACKER
    tracker.record("gpt-6-2-sol", SOL_USAGE, role="planner")
    tracker.record("gpt-6-2-sol", SOL_USAGE, role="planner")
    tracker.record("gpt-6-2-sol", SOL_USAGE, role="builder")
    tracker.record("gpt-6-2-sol", SOL_USAGE, role=None)
    assert spend_mod.call_counts_snapshot() == {
        "model_calls": {"planner": 2, "builder": 1, "unknown": 1},
        "tool_calls": {},
    }


def test_model_call_counts_without_usage(spend_mod):
    # A call with no reported usage still happened.
    spend_mod.TRACKER.record("gpt-6-2-sol", None, role="reviewer")
    spend_mod.TRACKER.record("gpt-6-2-sol", {}, role="reviewer")
    assert spend_mod.call_counts_snapshot()["model_calls"] == {"reviewer": 2}


def test_no_active_counter_counts_nothing(spend_mod):
    spend_mod._CALL_COUNTS.set(None)
    spend_mod.TRACKER.record("gpt-6-2-sol", SOL_USAGE, role="planner")
    spend_mod.record_tool_call("read_file")
    assert spend_mod.call_counts_snapshot() == {"model_calls": {}, "tool_calls": {}}


def test_tool_calls_counted_by_name(spend_mod):
    spend_mod.record_tool_call("read_file")
    spend_mod.record_tool_call("read_file")
    spend_mod.record_tool_call("run_shell")
    spend_mod.record_tool_call("  ")
    spend_mod.record_tool_call("read_file", 0)  # non-positive counts nothing
    assert spend_mod.call_counts_snapshot()["tool_calls"] == {
        "read_file": 2,
        "run_shell": 1,
        "unknown tool": 1,
    }


def test_tool_call_counts_from_response(flow_mod):
    messages = []
    messages += _tool_exchange("c1", "read_file", {"path": "crew/spend.py"}, "content")
    messages += _tool_exchange("c2", "run_shell", {"command": "ls"}, "ok")
    messages += _tool_exchange("c3", "run_shell", {"command": "pwd"}, "ok")
    assert flow_mod.tool_call_counts(AgentResponse(messages=messages)) == {
        "read_file": 1,
        "run_shell": 2,
    }


def test_tool_call_counts_empty_response(flow_mod):
    assert flow_mod.tool_call_counts(AgentResponse(messages=[])) == {}
    assert flow_mod.tool_call_counts("plain text, no messages") == {}


def test_response_tool_calls_land_in_attempt_counts(flow_mod, spend_mod):
    messages = _tool_exchange("c1", "read_file", {"path": "x.py"}, "content")
    flow_mod._count_response_tool_calls(AgentResponse(messages=messages))
    assert spend_mod.call_counts_snapshot()["tool_calls"] == {"read_file": 1}


def test_ledger_call_counts_partitioned_by_issue(ledger_mod, tmp_path):
    ledger = ledger_mod.Ledger(tmp_path / "ledger.jsonl")
    ledger.record("call_counts", issue_number=371,
                  model_calls={"planner": 2, "builder": 5}, tool_calls={"read_file": 3})
    ledger.record("call_counts", issue_number=372,
                  model_calls={"planner": 1}, tool_calls={})
    ledger.record("call_counts", issue_number=None,
                  model_calls={"planner": 1}, tool_calls={})
    rows = ledger.call_counts(371)
    assert len(rows) == 1
    assert rows[0]["event"] == "call_counts"
    assert rows[0]["model_calls"] == {"planner": 2, "builder": 5}
    assert rows[0]["tool_calls"] == {"read_file": 3}
    assert rows[0]["issue_number"] == 371
    assert ledger.call_counts(372)[0]["model_calls"] == {"planner": 1}
    assert ledger.call_counts(999) == []
    assert len(ledger.call_counts(None)) == 1


def test_settlement_records_call_counts(main_mod, config_mod, ledger_mod, spend_mod, tmp_path, monkeypatch):
    """run_one_task records one call_counts event per attempt, with
    the issue number, and the next attempt starts from zero."""
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "ensure_task_branch", lambda branch, ledger_path: branch)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    monkeypatch.setattr(main_mod, "close_task_issue", mock.Mock())
    monkeypatch.setattr(main_mod, "comment_on_task_issue", mock.Mock(return_value="https://example/1"))
    monkeypatch.setattr(main_mod, "settlement_note_posted", mock.Mock(return_value=False))
    # TaskPR.verify shells out to gh; the offline suite mocks it.
    monkeypatch.setattr(require_crew("tools").TaskPR, "verify", mock.Mock())

    planned = [
        ({"planner": 1}, {"read_file": 2}),
        ({"builder": 3}, {"run_shell": 1}),
    ]
    runs: list[None] = []

    async def _run(workflow, task, config, *, review, lessons, diagnose=None, audit=None, comment=None):
        model_calls, tool_calls = planned[len(runs)]
        for role, count in model_calls.items():
            for _ in range(count):
                spend_mod.record_model_call(role)
        for name, count in tool_calls.items():
            spend_mod.record_tool_call(name, count)
        _snapshot(review, ledger)
        _record_sign_off(ledger_mod, path, verdict="approved", pr_number=1,
                         issue_number=review.issue_number)
        runs.append(None)
        return ["merged PR #1"]

    monkeypatch.setattr(main_mod, "run_task", _run)
    assert main_mod.run_one_task(config, ledger, "do the thing", issue_number=7) == 0
    assert main_mod.run_one_task(config, ledger, "do the thing", issue_number=7) == 0
    events = ledger.call_counts(7)
    assert len(events) == 2
    assert events[0]["model_calls"] == {"planner": 1}
    assert events[0]["tool_calls"] == {"read_file": 2}
    assert events[1]["model_calls"] == {"builder": 3}
    assert events[1]["tool_calls"] == {"run_shell": 1}
