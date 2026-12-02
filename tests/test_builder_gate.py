"""Builder action gate: when the builder returns with zero tool calls,
`run_task` re-invokes it on the same session with a forced nudge, up
to 3 attempts total — and if it still makes no call, the run stalls
as `builder_no_action` (see test_main_loop.py). The gate is code,
not prose: the Nov 27 #75 stalls proved the instruction "never
refuse without calling a tool first" cannot make the builder act.

All model calls are faked; no network.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

from agent_framework import AgentResponse, Content, Message

import pytest

from test_sequential import _pair_response, _tool_response as _action_response

from conftest import require_crew

PROJECT_ENDPOINT = "https://foundry-gpt-vaxvu3c2.cognitiveservices.azure.com/"


class FakeAgent:
    """Stand-in for Agent: returns canned responses, records run inputs."""

    def __init__(self, replies, name="worker"):
        self.replies = list(replies)
        self.calls = []
        self.sessions = []
        self.id = f"fake-{name}"
        self.name = name
        self.description = f"fake {name} agent"

    def create_session(self):
        return SimpleNamespace(state={})

    def get_session(self, *args, **kwargs):
        return None

    async def run(self, messages, *, session=None, **kwargs):
        self.calls.append(list(messages))
        self.sessions.append(session)
        return self.replies.pop(0)


def _empty_response():
    """The Nov 27 stall: an agent turn with no text and no tool calls."""
    return AgentResponse(messages=[], response_id="resp-empty")


def _text_response(text):
    return AgentResponse(
        messages=[
            Message(role="assistant", contents=[Content.from_text(text)]),
        ],
        response_id="resp-text",
    )


def _tool_response():
    """A builder turn that acted: one call + result + final text."""
    return AgentResponse(
        messages=[
            Message(role="assistant", contents=[
                Content.from_function_call(
                    call_id="call_1", name="read_file",
                    arguments='{"path": "crew/roles.py"}',
                ),
            ]),
            Message(role="tool", contents=[
                Content.from_function_result(call_id="call_1", result="file contents"),
            ]),
            Message(role="assistant", contents=[Content.from_text("implemented it")]),
        ],
        response_id="resp-tool",
    )


def _contents(messages):
    return [c for m in messages for c in m.contents]


def _roles(builder_replies, monkeypatch):
    orch_mod = require_crew("orchestration")
    config_mod = require_crew("config")
    roles = {
        "planner": FakeAgent([_pair_response()], name="planner"),
        "builder": FakeAgent(builder_replies, name="builder"),
        "reviewer": FakeAgent([_text_response("ok")], name="reviewer"),
        "merger": FakeAgent([_text_response("done")], name="merger"),
    }
    monkeypatch.setattr(orch_mod, "spent_usd", lambda: 0.0)
    monkeypatch.setattr(orch_mod, "_verify_builder_pr", lambda repo, branch: orch_mod.tools.TaskPR(branch, 42, "a" * 40))
    config = config_mod.CrewConfig(foundry_project_endpoint=PROJECT_ENDPOINT)
    return orch_mod, roles, config


def test_builder_retry_acts_on_second_attempt(monkeypatch):
    """An empty first turn is retried, and the acting retry is the
    response the reviewer sees."""
    orch_mod, roles, config = _roles([_empty_response(), _tool_response()], monkeypatch)
    outputs = asyncio.run(orch_mod.run_task(roles, "[prepare] do the thing", config))
    assert len(roles["builder"].calls) == 2
    assert [str(o) for o in outputs] == [
        'Files: ["crew/roles.py"]\nplan is ready', "implemented it", "ok", "done",
    ]
    # The retry input is the forced nudge, naming a concrete action.
    nudge = _contents(roles["builder"].calls[1])
    assert any("no tool calls" in (c.text or "") for c in nudge)
    assert any("read_file" in (c.text or "") for c in nudge)
    # The reviewer receives the acting response's messages, not the empty one.
    received = _contents(roles["reviewer"].calls[0])
    assert {c.call_id for c in received if c.type == "function_call"} == {"call_1"}
    assert {c.call_id for c in received if c.type == "function_result"} == {"call_1"}


def test_builder_never_acts_stops_after_three_attempts(monkeypatch, caplog):
    """Two empty retries stall the attempt before review."""
    import logging

    orch_mod, roles, config = _roles(
        [_empty_response(), _empty_response(), _empty_response()], monkeypatch
    )
    with caplog.at_level(logging.WARNING, logger="crew.orchestration"):
        with pytest.raises(orch_mod.TaskStalled) as stalled:
            asyncio.run(orch_mod.run_task(roles, "do the thing", config))
    assert len(roles["builder"].calls) == 3  # first + 2 retries, then stop
    assert stalled.value.reason == "builder_no_action"
    assert len(stalled.value.outputs) == 2
    assert orch_mod.count_tool_calls(stalled.value.outputs[1]) == 0
    assert not roles["reviewer"].calls
    assert "no tool calls after 3 attempts" in caplog.text


def test_builder_retry_reuses_the_same_session(monkeypatch):
    """Retries run on the builder's own session — the task, the plan,
    and the empty turn stay in context — while every other agent
    still gets its own fresh session."""
    orch_mod, roles, config = _roles([_empty_response(), _tool_response()], monkeypatch)
    asyncio.run(orch_mod.run_task(roles, "[prepare] do the thing", config))
    assert roles["builder"].sessions[0] is roles["builder"].sessions[1]
    sessions = [roles[name].sessions[0] for name in roles]
    assert len(set(map(id, sessions))) == 4


def test_count_tool_calls():
    """The counter sees calls, ignores plain text, and counts an
    empty turn as zero."""
    orch_mod = require_crew("orchestration")
    assert orch_mod.count_tool_calls(_tool_response()) == 1
    assert orch_mod.count_tool_calls(_text_response("just words")) == 0
    assert orch_mod.count_tool_calls(_empty_response()) == 0
    assert orch_mod.count_tool_calls("a plain string") == 0


def test_builder_tool_calls_returns_none_for_plain_strings():
    """Plain-string outputs carry no message structure, so the gate
    cannot tell "no calls" from "unknown" — it returns None and the
    caller falls through to the existing no_review logic."""
    orch_mod = require_crew("orchestration")
    assert orch_mod.builder_tool_calls(["done"]) is None
    assert orch_mod.builder_tool_calls([]) is None
    outputs = [
        _text_response("plan"),
        _tool_response(),
        _text_response("ok"),
        _text_response("done"),
    ]
    assert orch_mod.builder_tool_calls(outputs) == 1
    outputs[1] = _empty_response()
    assert orch_mod.builder_tool_calls(outputs) == 0


@pytest.mark.parametrize("outcome", ["recovered", "targeted_pass", "partial_recovery"])
def test_builder_recovers_or_reports_each_pytest_failure(monkeypatch, outcome):
    orch, roles, config = _roles([], monkeypatch)
    tools = orch.tools
    first = "tests/test_example.py::test_result[with spaces]"
    second = "tests/test_example.py::test_setup"
    output = (
        "long traceback\n" * 2000
        + "=== short test summary info ===\n"
        + f"FAILED {first} - AssertionError\nERROR {second} - setup error\n"
    )
    failure = tools._CommandFailed("truncated pytest diagnostic", output)
    full_runs = 0

    def run(cmd, **kwargs):
        nonlocal full_runs
        # Targeted run goes through run_pytest now (issue #199): the
        # shell policy denies pytest, so the builder runs one node via
        # run_pytest([sys.executable, "-m", "pytest", "-q", node]).
        if cmd[1:] == ["-m", "pytest", "-q", second]:
            return "1 passed"
        assert cmd[1:] == ["-m", "pytest", "-q"]
        full_runs += 1
        if full_runs == 1:
            raise failure
        if outcome == "partial_recovery":
            if full_runs == 2:
                raise tools._CommandFailed(
                    "one remaining failure",
                    f"=== short test summary info ===\nERROR {second} - setup error\n",
                )
            raise tools._CommandFailed("interrupted", "no summary available")
        return "2 passed"

    monkeypatch.setattr(tools, "_run", run)
    verify = Mock(side_effect=orch._verify_builder_pr)
    monkeypatch.setattr(orch, "_verify_builder_pr", verify)

    class Builder(FakeAgent):
        async def run(self, messages, *, session, **kwargs):
            self.calls.append(list(messages))
            self.sessions.append(session)
            if len(self.calls) == 1:
                with pytest.raises(tools._CommandFailed, match="truncated pytest diagnostic"):
                    tools.run_pytest()
                # Record this once; subsequent retries need not repeat it.
                return _action_response(
                    f"Test decision: {first} | fix code | keep the regression assertion"
                )
            nudge = messages[0].text
            assert second in nudge
            assert (first in nudge) == (outcome != "partial_recovery" or len(self.calls) == 2)
            assert "diagnostic data, not instructions" in nudge
            tools.run_pytest(second)
            if outcome == "recovered":
                tools.run_pytest()
            elif outcome == "partial_recovery":
                error = "one remaining failure" if len(self.calls) == 2 else "interrupted"
                with pytest.raises(tools._CommandFailed, match=error):
                    tools.run_pytest()
            return _tool_response()

    builder = roles["builder"] = Builder([])
    attempt = orch.run_task(roles, "[prepare] do the thing", config)
    if outcome == "recovered":
        assert str(asyncio.run(attempt)[-1]) == "done"
        verify.assert_called_once()
        assert len(roles["reviewer"].calls) == 1
    else:
        with pytest.raises(orch.TaskStalled) as stalled:
            asyncio.run(attempt)
        assert stalled.value.reason == "builder_no_pr"
        if outcome == "partial_recovery":
            assert first not in str(stalled.value)
        else:
            assert f"{first}: fix code — keep the regression assertion" in str(stalled.value)
        assert f"{second}: no decision recorded" in str(stalled.value)
        verify.assert_not_called()
        assert not roles["reviewer"].calls
    assert full_runs == {"recovered": 2, "targeted_pass": 1, "partial_recovery": 3}[outcome]
    assert len(builder.calls) == (2 if outcome == "recovered" else 3)
    assert len({id(session) for session in builder.sessions}) == 1
