import asyncio

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from crew import orchestration as flow, spend
from crew.config import CrewConfig
from crew.tools import TaskPR
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response

scenarios("features/budget_stop.feature")


@given("the default crew budget and an unexpired global deadline", target_fixture="budget")
def budget(monkeypatch, tmp_path):
    tracker = spend.SpendTracker()
    monkeypatch.setattr(spend, "TRACKER", tracker)
    config = CrewConfig(deadline_iso="2099-01-01T00:00:00Z", ledger_path=str(tmp_path / "ledger"))
    monkeypatch.setattr(flow, "_verify_builder_pr", lambda repo, branch: TaskPR(branch, 42, "a" * 40))
    return tracker, config


def run(config, planner=None):
    merger_reply = _text_response("left open")
    merger_reply.messages[-1].author_name = "merger"
    roles = dict(planner=planner or FakeAgent([_pair_response()]),
                 builder=FakeAgent([_tool_response("built")]),
                 reviewer=FakeAgent([_text_response("reviewed")]),
                 merger=FakeAgent([merger_reply]))
    return asyncio.run(flow.run_task(roles, "[prepare] Update docs", config))


@when("independent runs start with $189.99 and $190.00 in tracked spend", target_fixture="global_runs")
def global_runs(budget):
    tracker, config = budget
    tracker.reset(starting_usd=189.99)
    completed = run(config)
    tracker.reset(starting_usd=190.00)
    with pytest.raises(RuntimeError, match="crew stopped before starting") as refused:
        asyncio.run(flow.run_task({}, "Update docs", config))
    return completed, refused.value


@then("only the run below $190 starts and the other reports the $190.00 stop line")
def global_stop(global_runs):
    completed, refused = global_runs
    # The run below the stop line ends with the task left open: the
    # pipeline ran through to the merger, whose response is the run's
    # last output.
    assert [name for name, _ in flow.agent_summaries(completed)][-1] == "merger"
    assert "reached the stop line $190.00" in str(refused)


@when(parsers.parse("independent attempts reach just below and exactly the {cap} cap"),
      target_fixture="attempts")
def attempts(budget, cap, monkeypatch):
    tracker, config = budget
    tracker.reset(starting_usd=40)
    now = 0.0
    monkeypatch.setattr(spend, "monotonic", lambda: now)

    class Planner(FakeAgent):
        async def run(self, messages, *, session):
            nonlocal now
            if cap == "$3.00":
                spend.record_usage("gpt-6-2-sol", {"output_token_count": 299_000 if below else 300_000})
            else:
                assert cap == "59 minutes"
                now += 59 * 60 - int(below)
            return await super().run(messages, session=session)

    below = True
    completed = run(config, Planner([_pair_response()]))
    below = False
    with pytest.raises(flow.TaskStalled) as stalled:
        run(config, Planner([_pair_response()]))
    return completed, stalled.value


@then(parsers.parse('only the boundary attempt stalls with "{reason}" before the builder runs'))
def task_stop(attempts, reason):
    completed, stalled = attempts
    # The below-cap attempt ends with the task left open: the pipeline
    # ran through to the merger, whose response is the run's last output.
    assert [name for name, _ in flow.agent_summaries(completed)][-1] == "merger"
    assert stalled.reason == "task_cap_exceeded"
    assert reason in str(stalled)
    assert "Node: builder" in str(stalled)
    # Exactly one output — the plan: the stall happened after the plan
    # was verified and before the builder ran.
    assert len(stalled.outputs) == 1
    assert str(stalled.outputs[0]).startswith("Behavior:")
    assert 'Files: ["crew/roles.py"]' in str(stalled.outputs[0])
    assert "planner -> builder (plan verified)" in str(stalled)


@then("another task starts without resetting cumulative spend")
def next_task(budget):
    tracker, config = budget
    before = tracker.total_usd()
    assert before >= 40
    # The next task ends with the task left open: the pipeline ran
    # through to the merger, whose response is the run's last output.
    assert [name for name, _ in flow.agent_summaries(run(config))][-1] == "merger"
    assert tracker.total_usd() == before
