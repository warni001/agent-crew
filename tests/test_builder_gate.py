"""Builder action gate: when the builder returns with zero tool calls,
`run_task` routes to the planner for a re-plan with the failure
evidence — it does not re-invoke the builder with the same plan
(the blind retry is out of part 1). The gate is code, not prose:
the Nov 27 #75 stalls proved the instruction "never refuse without
calling a tool first" cannot make the builder act. Test failures
accumulate across builder invocations in the run (a targeted pass
does not clear them; only a full-suite pass does), so a builder
that never re-runs the full suite cannot hide a failure.

All model calls are faked; no network.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import Mock

from agent_framework import AgentResponse, Content, Message

import pytest

from test_sequential import _BEHAVIOR, _pair_response, _tool_response as _action_response

from conftest import null_audit, require_crew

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


def _roles(builder_replies, monkeypatch, planner_replies=None):
    orch_mod = require_crew("orchestration")
    config_mod = require_crew("config")
    roles = {
        "planner": FakeAgent(planner_replies or [_pair_response()], name="planner"),
        "builder": FakeAgent(builder_replies, name="builder"),
        "reviewer": FakeAgent([_text_response("ok")], name="reviewer"),
        "merger": FakeAgent([_text_response("done")], name="merger"),
    }
    monkeypatch.setattr(orch_mod, "spent_usd", lambda: 0.0)
    monkeypatch.setattr(orch_mod, "_verify_builder_pr", lambda repo, branch: orch_mod.tools.TaskPR(branch, 42, "a" * 40))
    config = config_mod.CrewConfig(foundry_project_endpoint=PROJECT_ENDPOINT)
    return orch_mod, roles, config


def test_builder_no_action_replans_with_new_plan(monkeypatch):
    """An empty first turn routes to the planner for a re-plan, and
    the builder's second turn (with the new plan) is the response
    the reviewer sees."""
    orch_mod, roles, config = _roles(
        [_empty_response(), _tool_response()], monkeypatch,
        planner_replies=[_pair_response(), _pair_response("revised plan")],
    )
    outputs = asyncio.run(orch_mod.run_task(roles, "[prepare] do the thing", config,
                                            audit=null_audit))
    assert len(roles["planner"].calls) == 2
    assert len(roles["builder"].calls) == 2
    # The router records every role invocation, including the
    # empty first builder turn and the re-plan.
    assert [str(o) for o in outputs] == [
        'Files: ["crew/roles.py"]\nplan is ready' + _BEHAVIOR,
        "",
        'Files: ["crew/roles.py"]\nrevised plan' + _BEHAVIOR,
        "implemented it", "ok", "done",
    ]
    # The re-plan input names the no-action failure; the second
    # builder turn gets the revised plan.
    assert any("no tool calls" in (m.text or "") for m in roles["planner"].calls[1])
    assert any("revised plan" in (m.text or "") for m in roles["builder"].calls[1])
    # The reviewer receives the acting response's messages, not the empty one.
    received = _contents(roles["reviewer"].calls[0])
    assert {c.call_id for c in received if c.type == "function_call"} == {"call_1"}
    assert {c.call_id for c in received if c.type == "function_result"} == {"call_1"}


def test_builder_gets_fresh_session_per_invocation(monkeypatch):
    """Each builder invocation runs on its own fresh session — the
    router creates a new session per node visit — while every other
    agent still gets its own fresh session."""
    orch_mod, roles, config = _roles(
        [_empty_response(), _tool_response()], monkeypatch,
        planner_replies=[_pair_response(), _pair_response("revised plan")],
    )
    asyncio.run(orch_mod.run_task(roles, "[prepare] do the thing", config, audit=null_audit))
    assert roles["builder"].sessions[0] is not roles["builder"].sessions[1]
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
    """A builder test failure routes to the planner for a re-plan.
    The failures accumulate across invocations in the run, so a
    targeted pass that never re-runs the full suite cannot hide
    the earlier failure (the targeted-pass trap)."""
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
                # Record this once; subsequent invocations need not repeat it.
                return _action_response(
                    f"Test decision: {first} | fix code | keep the regression assertion"
                )
            # The second invocation gets the planner's new plan (not a
            # nudge): the failure evidence went to the planner. Run
            # the targeted test for the second node (it passes now).
            tools.run_pytest(second)
            if outcome == "recovered":
                tools.run_pytest()
            elif outcome == "partial_recovery":
                error = "one remaining failure"
                with pytest.raises(tools._CommandFailed, match=error):
                    tools.run_pytest()
            # targeted_pass: no full-suite re-run — the trap.
            return _tool_response()

    builder = roles["builder"] = Builder([])
    # The planner needs a third reply for the non-recovered outcomes:
    # a question escalation, so the run stalls deterministically
    # (planner_question) after the second re-plan instead of looping.
    question = _pair_response(
        "Question: Should we keep fixing the remaining failures?\n"
        "Options: keep fixing; stop\n"
        "Recommendation: keep fixing, because the failures are named"
    )
    roles["planner"].replies = [
        _pair_response(),
        _pair_response("revised plan"),
        question,
    ] if outcome != "recovered" else [_pair_response(), _pair_response("revised plan")]
    attempt = orch.run_task(roles, "[prepare] do the thing", config, audit=null_audit)
    if outcome == "recovered":
        assert str(asyncio.run(attempt)[-1]) == "done"
        verify.assert_called_once()
        assert len(roles["reviewer"].calls) == 1
    elif outcome == "targeted_pass":
        # The builder never re-ran the full suite, so the failures
        # persist identically across the retry — the same (transition,
        # failure) pair fires a second time, and the run stalls as a
        # loop (part 2) instead of reaching the planner's question.
        # The loop stall carries the accumulation: the first
        # occurrence's detail names the persistent failure and the
        # decision recorded for it, so the trap cannot hide it.
        with pytest.raises(orch.TaskStalled) as stalled:
            asyncio.run(attempt)
        assert stalled.value.reason == "task_loop_detected"
        assert f"{first}: fix code — keep the regression assertion" in str(stalled.value)
    else:
        with pytest.raises(orch.TaskStalled) as stalled:
            asyncio.run(attempt)
        assert stalled.value.reason == "planner_question"
        # The second re-plan input names the failures that persisted
        # across the re-plan — the accumulation the targeted-pass
        # trap would have hidden.
        replan_input = roles["planner"].calls[2]
        replan_text = "\n".join(m.text or "" for m in replan_input)
        assert first not in replan_text
        assert f"{second}: no decision recorded" in replan_text
        verify.assert_not_called()
        assert not roles["reviewer"].calls
    assert full_runs == {"recovered": 2, "targeted_pass": 1, "partial_recovery": 2}[outcome]
    assert len(builder.calls) == 2
