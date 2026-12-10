"""Acceptance: the reviewer gets a curated handoff, not the builder's
full tool transcript (#420).

The reviewer node passes the plan, the verified PR number and head,
the builder's final text, and the failing-test decisions — 0 raw
tool call/result pairs. The transcript stays in the run record and
the container log. Other roles' inputs are unchanged.
"""

import asyncio
from dataclasses import dataclass, field
from unittest.mock import Mock

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_sequential import (
    FakeAgent, PROJECT_ENDPOINT, _pair_response, _text_response, _tool_response,
)

scenarios("features/reviewer_context.feature")

BRANCH = "crew/task-1"
HEAD = "a" * 40
TASK = "[prepare] do the thing"
PLAN = 'Files: ["crew/roles.py"]\nDo the thing.'
DECISIONS = {
    "tests/test_a.py::test_one": "fix code — wrong assertion",
    "tests/test_b.py::test_two": "update test — stale expectation",
}


def joined_text(messages):
    return "\n".join(
        str(c) for m in messages for c in (m.contents or []))


def raw_pair_count(messages):
    return sum(
        1 for m in messages for c in (m.contents or [])
        if getattr(c, "type", None) in ("function_call", "function_result"))


@dataclass
class Context:
    previous: object = None
    plan_text: str | None = None
    decisions: dict | None = None
    reviewer_messages: list = field(default_factory=list)
    planner_inputs: list = field(default_factory=list)
    builder_inputs: list = field(default_factory=list)


@pytest.fixture
def context():
    return Context()


def _reviewer_input(context, tmp_path):
    config = CrewConfig(ledger_path=str(tmp_path / "ledger.jsonl"),
                        deadline_iso="2099-01-01T00:00:00Z")
    Ledger(config.ledger_path)
    review = flow.ReviewAttempt(BRANCH, issue_number=7)
    review.target = tools.TaskPR(BRANCH, 42, HEAD)
    seen = {}

    async def run(messages=None, session=None):
        seen["messages"] = messages
        return _text_response("reviewed")

    asyncio.run(flow._run_reviewer(
        Mock(run=run), context.previous, None, review, config, [],
        plan_text=context.plan_text, decisions=context.decisions))
    return seen["messages"]


@given("a verified PR on the task branch")
def verified_pr(context):
    context.previous = _tool_response("builder did its part")
    context.plan_text = PLAN
    context.decisions = None


@given(parsers.parse('a builder response with a final text and "{count}" failing-test decisions'))
def final_text_and_decisions(context, count):
    assert int(count) == len(DECISIONS)
    context.previous = _tool_response("builder final text")
    context.plan_text = PLAN
    context.decisions = dict(DECISIONS)


@given("a builder response with tool call and result pairs")
def tool_pairs(context):
    context.previous = _tool_response("builder did its part")
    context.plan_text = PLAN
    context.decisions = None


@given("the planner and builder handoffs")
def other_handoffs(context):
    context.plan_text = None


@when("the reviewer node builds its input")
def build_reviewer_input(context, tmp_path):
    context.reviewer_messages = _reviewer_input(context, tmp_path)


@when("their inputs are built")
def build_other_inputs(context, monkeypatch):
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        lambda repo, branch: tools.TaskPR(branch, 42, HEAD))
    monkeypatch.setattr(flow, "spent_usd", lambda: 0.0)
    roles = {
        name: FakeAgent([_text_response(f"{name} did its part")], name=name)
        for name in ("planner", "reviewer", "merger")
    }
    roles["planner"].replies = [_pair_response("planner did its part")]
    roles["builder"] = FakeAgent(
        [_tool_response("builder did its part")], name="builder")
    config = CrewConfig(foundry_project_endpoint=PROJECT_ENDPOINT)
    asyncio.run(flow.run_task(roles, TASK, config))
    context.planner_inputs = roles["planner"].calls
    context.builder_inputs = roles["builder"].calls


@then(parsers.parse(
    'the input carries the "{plan}", the PR number, and the head "{head}"'))
def carries_plan_and_pr(context, plan, head):
    text = joined_text(context.reviewer_messages)
    assert PLAN in text
    assert "PR #42" in text
    assert f"at head {HEAD}" in text


@then("the input carries the final text and both test decisions")
def carries_final_text_and_decisions(context):
    text = joined_text(context.reviewer_messages)
    assert "builder final text" in text
    for node, decision in DECISIONS.items():
        assert node in text
        assert decision in text


@then(parsers.parse('the input carries "{count}" raw tool call/result pairs'))
def no_raw_pairs(context, count):
    assert raw_pair_count(context.reviewer_messages) == int(count)


@then("they still carry the previous agent's messages verbatim")
def others_unchanged(context):
    planner_texts = [c.text for m in context.planner_inputs[0]
                     for c in (m.contents or []) if c.type == "text"]
    assert planner_texts == [TASK]
    builder_contents = [c for m in context.builder_inputs[0]
                        for c in (m.contents or [])]
    assert {c.call_id for c in builder_contents if c.type == "function_call"} == {"call_1"}
    assert {c.call_id for c in builder_contents if c.type == "function_result"} == {"call_1"}
    assert any(c.type == "text" and "planner did its part" in c.text
               for c in builder_contents)
