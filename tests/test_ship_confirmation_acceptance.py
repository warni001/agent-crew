import asyncio
from unittest.mock import AsyncMock

from pytest_bdd import given, parsers, scenarios, then, when

from conftest import require_crew
from crew.config import CrewConfig
from test_sequential import FakeAgent, _text_response, _tool_response
from test_ship import CONFIG, HEAD

scenarios("features/ship_confirmation.feature")


@given("a ship that confirms the merge at the approved head", target_fixture="ship_setup")
def ship_setup(monkeypatch, tmp_path):
    flow = require_crew("orchestration")
    monkeypatch.setattr(flow, "_plan_read_problem", lambda response: None)
    monkeypatch.setattr(
        flow, "_verify_builder_pr",
        lambda repo, branch: flow.tools.TaskPR(branch, 42, HEAD),
    )
    config = CrewConfig(
        ledger_path=str(tmp_path / "ledger.jsonl"), deadline_iso=CONFIG.deadline_iso
    )
    ship = AsyncMock(return_value=("merged", "GitHub confirmed PR #42 merged at approved head"))
    monkeypatch.setattr(flow, "_ship_once", ship)
    return flow, config


@when(parsers.re(r'the task runs with prefix "(?P<prefix>[^"]*)"'), target_fixture="outputs")
def run_task(ship_setup, prefix):
    flow, config = ship_setup
    roles = {name: FakeAgent([_text_response("done")], name=name)
             for name in ("planner", "reviewer", "merger")}
    roles["builder"] = FakeAgent([_tool_response("updated PR #42")], name="builder")
    return flow, asyncio.run(
        flow.run_task(roles, f"{prefix}Prepare and ship a PR", config)
    )


@then("the merger reports the confirmed merge at the approved head")
def check_confirmation(outputs):
    flow, run_outputs = outputs
    role, text = flow.agent_summaries(run_outputs)[-1]
    assert role == "merger"
    assert "GitHub confirmed PR #42 merged" in text
    assert "approved head" in text
