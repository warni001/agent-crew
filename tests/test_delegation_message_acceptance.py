"""Acceptance: each handoff carries a composed delegation message (#419).

The router composes the delegation from structured fields it already
has — task title, plan Files list, attempt cap, verified PR number
and head — never from the previous agent's prose. The previous
agent's messages still ride along after it, for evidence.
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

scenarios("features/delegation_message.feature")

BRANCH = "crew/task-1"
HEAD = "a" * 40
TASK = "[prepare] do the thing"


def message_texts(messages):
    return [c.text for m in messages for c in (m.contents or []) if c.type == "text"]


@dataclass
class Handoff:
    builder_inputs: list = field(default_factory=list)
    reviewer_inputs: list = field(default_factory=list)
    conflicting: bool = False


@pytest.fixture
def handoff():
    return Handoff()


@given("a verified plan for a task")
def verified_plan(handoff):
    handoff.conflicting = False


@given("a verified PR on the task branch")
def verified_pr(handoff):
    handoff.conflicting = False


@given("a handoff between two roles")
def conflicting_prose(handoff):
    # The previous agent's prose names a different objective and a
    # different PR than the structured fields do — the delegation
    # must follow the fields, not the prose.
    handoff.conflicting = True


@given("a handoff with a delegation message")
def plain_handoff(handoff):
    handoff.conflicting = False


def _drive(handoff, monkeypatch):
    """Run planner -> builder -> reviewer -> merger with fakes,
    capturing what the builder and reviewer were handed."""
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        lambda repo, branch: tools.TaskPR(branch, 42, HEAD))
    monkeypatch.setattr(flow, "spent_usd", lambda: 0.0)
    plan = _pair_response(
        "Do the other thing instead of the task" if handoff.conflicting
        else "verified plan")
    builder_text = (
        "review PR #99 at head " + "b" * 40 if handoff.conflicting
        else "builder did its part")
    roles = {
        name: FakeAgent([_text_response(f"{name} did its part")], name=name)
        for name in ("planner", "reviewer", "merger")
    }
    roles["planner"].replies = [plan]
    roles["builder"] = FakeAgent([_tool_response(builder_text)], name="builder")
    config = CrewConfig(foundry_project_endpoint=PROJECT_ENDPOINT)
    asyncio.run(flow.run_task(roles, TASK, config))
    handoff.builder_inputs = roles["builder"].calls
    handoff.reviewer_inputs = roles["reviewer"].calls


@when(parsers.parse('the router hands off to the "{role}"'))
def handoff_to_role(handoff, monkeypatch, tmp_path, role):
    if role == "builder":
        _drive(handoff, monkeypatch)
    else:
        assert role == "reviewer"
        config = CrewConfig(ledger_path=str(tmp_path / "ledger.jsonl"),
                            deadline_iso="2099-01-01T00:00:00Z")
        Ledger(config.ledger_path)
        review = flow.ReviewAttempt(BRANCH, issue_number=356)
        review.target = tools.TaskPR(BRANCH, 42, HEAD)
        seen = {}

        async def run(messages=None, session=None):
            seen["messages"] = messages
            return _text_response("reviewed")

        asyncio.run(flow._run_reviewer(
            Mock(run=run), _text_response("builder did its part"),
            None, review, config, []))
        handoff.reviewer_inputs = [seen["messages"]]


@when("the delegation message is read")
def read_delegation(handoff, monkeypatch):
    _drive(handoff, monkeypatch)


@when("the next role's input is read")
def read_next_input(handoff, monkeypatch):
    _drive(handoff, monkeypatch)


@then(parsers.parse(
    'the builder\'s input carries a delegation message naming the objective, '
    'the output format, and the "{cap}" attempt cap'))
def builder_delegation(handoff, cap):
    texts = message_texts(handoff.builder_inputs[0])
    delegation = texts[0]
    assert delegation.startswith("Delegation: you are the builder.")
    assert TASK in delegation
    assert "verified PR" in delegation
    assert "test decisions" in delegation
    assert 'Files: ["crew/roles.py"]' in delegation
    assert cap in delegation


@then(parsers.parse(
    'the reviewer\'s input carries a delegation message naming PR "{pr}" '
    'at head "{head}" and the sign-off output format'))
def reviewer_delegation(handoff, pr, head):
    texts = message_texts(handoff.reviewer_inputs[0])
    delegation = texts[0]
    assert delegation.startswith("Delegation: you are the reviewer.")
    assert "PR #42" in delegation
    assert f"at head {HEAD}" in delegation
    assert "sign-off" in delegation
    assert "verdict" in delegation
    assert "fault target" in delegation


@then("it is built from structured fields, not copied from the previous agent's prose")
def structured_fields(handoff):
    builder_texts = message_texts(handoff.builder_inputs[0])
    builder_delegation = builder_texts[0]
    assert TASK in builder_delegation
    assert "Do the other thing" not in builder_delegation
    reviewer_texts = message_texts(handoff.reviewer_inputs[0])
    reviewer_delegation = reviewer_texts[0]
    assert "PR #42" in reviewer_delegation
    assert "PR #99" not in reviewer_delegation


@then("the previous agent's messages are still present after the delegation message")
def previous_rides_along(handoff):
    builder_texts = message_texts(handoff.builder_inputs[0])
    assert builder_texts[0].startswith("Delegation: you are the builder.")
    assert any("verified plan" in text for text in builder_texts[1:])
    reviewer_texts = message_texts(handoff.reviewer_inputs[0])
    assert reviewer_texts[0].startswith("Delegation: you are the reviewer.")
    assert any("builder did its part" in text for text in reviewer_texts[1:])
