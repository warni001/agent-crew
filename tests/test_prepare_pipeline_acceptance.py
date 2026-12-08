import asyncio

from pytest_bdd import given, scenarios, then, when

from conftest import require_crew
from test_sequential import (
    PROJECT_ENDPOINT,
    FakeAgent,
    _pair_response,
    _text_response,
    _tool_response,
)

scenarios("features/prepare_pipeline.feature")


def _named(reply, name):
    """Stamp the reply with its role, so the summary names it."""
    reply.messages[-1].author_name = name
    return reply


@given(
    "a prepare-mode task with a planner, a builder, a reviewer, and a merger",
    target_fixture="task",
)
def prepare_task(monkeypatch):
    orch_mod = require_crew("orchestration")
    config_mod = require_crew("config")
    monkeypatch.setattr(
        orch_mod, "_verify_builder_pr",
        lambda repo, branch: orch_mod.tools.TaskPR(branch, 42, "a" * 40),
    )
    monkeypatch.setattr(orch_mod, "spent_usd", lambda: 0.0)
    roles = {
        "planner": FakeAgent([_named(_pair_response(), "planner")], name="planner"),
        "builder": FakeAgent([_named(_tool_response("got it"), "builder")], name="builder"),
        "reviewer": FakeAgent([_named(_text_response("ok"), "reviewer")], name="reviewer"),
        "merger": FakeAgent([_named(_text_response("done"), "merger")], name="merger"),
    }
    config = config_mod.CrewConfig(foundry_project_endpoint=PROJECT_ENDPOINT)
    return orch_mod, roles, config


@when("the task runs", target_fixture="outputs")
def run_task(task):
    orch_mod, roles, config = task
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
