import asyncio
import logging

from pytest_bdd import given, scenarios, then, when

from conftest import require_crew
from test_observability import PROJECT_ENDPOINT, FakeAgent, _resp, _resp_with_tool

scenarios("features/run_observability.feature")


@given(
    "a prepare-mode task with a planner, a builder, a reviewer, and a merger",
    target_fixture="task",
)
def observability_task(monkeypatch):
    orch_mod = require_crew("orchestration")
    config_mod = require_crew("config")
    roles = {
        name: FakeAgent([_resp(name, f"{name} did its part")], name=name)
        for name in ("planner", "reviewer", "merger")
    }
    # The builder's reply must carry a tool call: a text-only builder
    # turn trips the action gate and is retried (see test_builder_gate).
    roles["builder"] = FakeAgent(
        [_resp_with_tool("builder", "builder did its part", "run_shell", "ok")],
        name="builder",
    )
    monkeypatch.setattr(orch_mod, "spent_usd", lambda: 0.0)
    monkeypatch.setattr(orch_mod, "_plan_read_problem", lambda response: None)
    monkeypatch.setattr(
        orch_mod, "_verify_builder_pr",
        lambda repo, branch: orch_mod.tools.TaskPR(branch, 42, "a" * 40),
    )
    config = config_mod.CrewConfig(foundry_project_endpoint=PROJECT_ENDPOINT)
    return orch_mod, roles, config


@when("the task runs", target_fixture="outputs")
def run_task(task, caplog):
    orch_mod, roles, config = task
    with caplog.at_level(logging.INFO, logger="crew.orchestration"):
        return orch_mod, asyncio.run(
            orch_mod.run_task(roles, "[prepare] do the thing", config)
        )


@then("the outputs are the four roles' responses in pipeline order")
def check_order(outputs):
    orch_mod, run_outputs = outputs
    assert [name for name, _ in orch_mod.agent_summaries(run_outputs)] == [
        "planner",
        "builder",
        "reviewer",
        "merger",
    ]


@then("each role's response text is non-empty")
def check_response_text(outputs):
    orch_mod, run_outputs = outputs
    for name, text in orch_mod.agent_summaries(run_outputs):
        assert text and text.strip(), f"{name} returned blank response text"


@then("each role's response is logged")
def check_logged(outputs, caplog):
    for name in ("planner", "builder", "reviewer", "merger"):
        assert f"{name} response:" in caplog.text
