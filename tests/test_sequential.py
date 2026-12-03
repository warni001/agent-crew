"""Sequential orchestration: planner -> builder -> reviewer -> merger,
one pass, each agent seeing only the previous agent's response.

Contract (see crew/orchestration.py): `run_task` runs the four role
agents directly, in order, each on its own fresh session, each
receiving only the previous agent's response messages. That is the
whole 400 fix — Magentic shared every participant's tool transcript
with every other participant, and under Responses chaining a foreign
function_result with no function_call in the chain 400s. The
explicit sequence passes only the previous response, and each agent
owns a fresh session, so a tool transcript enters the next agent's
chain as a matched call+result pair on its first, stateless call.
Agents run on the framework default store=True; store=False was the
Nov 19 workaround and is gone. No manager agent exists anymore.
The sequence replaced the fixed SequentialBuilder chain (Nov 27,
#75) so a gate can sit after the builder: when the builder returns
with zero tool calls, it is re-invoked on the same session with a
forced nudge, up to 3 attempts total.

All model calls are faked; no network.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from agent_framework import AgentResponse, Content, Message
import pytest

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


def _pair_response(text="plan is ready", *, result="file contents", path="crew/roles.py", exception=None):
    """A tool-using agent's response: call + result + final text.

    This is what a real Agent returns after its client-side function
    loop (ChatResponse.from_updates aggregates every turn): the
    function_call, its function_result, and the final text message.
    """
    return AgentResponse(
        messages=[
            Message(role="assistant", contents=[
                Content.from_function_call(
                    call_id="call_1", name="read_file",
                    arguments={"path": path},
                ),
            ]),
            Message(role="tool", contents=[
                Content.from_function_result(call_id="call_1", result=result, exception=exception),
            ]),
            Message(role="assistant", contents=[Content.from_text(f'Files: ["crew/roles.py"]\n{text}')]),
        ],
        response_id="resp-1",
    )


def _text_response(text):
    return AgentResponse(
        messages=[
            Message(role="assistant", contents=[Content.from_text(text)]),
        ],
        response_id="resp-2",
    )


def _tool_response(text):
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
            Message(role="assistant", contents=[Content.from_text(text)]),
        ],
        response_id="resp-tool",
    )


def _contents(messages):
    return [c for m in messages for c in m.contents]


def test_run_task_sequences_agents_with_only_previous_response(monkeypatch):
    """run_task runs planner->builder->reviewer->merger in order, each
    agent on its own fresh session, each receiving only the previous
    agent's response messages — the explicit sequence that replaced
    the fixed SequentialBuilder chain, so a gate can sit after the
    builder."""
    orch_mod = require_crew("orchestration")
    config_mod = require_crew("config")
    monkeypatch.setattr(orch_mod, "_verify_builder_pr", lambda repo, branch: orch_mod.tools.TaskPR(branch, 42, "a" * 40))
    roles = {
        name: FakeAgent([_text_response(f"{name} did its part")], name=name)
        for name in ("planner", "reviewer", "merger")
    }
    # The builder's reply must carry a tool call: a text-only builder
    # turn trips the action gate and is retried (see test_builder_gate).
    roles["builder"] = FakeAgent(
        [_tool_response("builder did its part")], name="builder"
    )
    monkeypatch.setattr(orch_mod, "spent_usd", lambda: 0.0)
    roles["planner"].replies = [_pair_response("planner did its part")]
    config = config_mod.CrewConfig(foundry_project_endpoint=PROJECT_ENDPOINT)
    task = "[prepare] do the thing"
    outputs = asyncio.run(orch_mod.run_task(roles, task, config))
    assert [str(o) for o in outputs] == [
        'Files: ["crew/roles.py"]\nplanner did its part',
        "builder did its part",
        "reviewer did its part",
        "merger did its part",
    ]
    # The planner gets the task as one user message; every later
    # agent gets only the previous response's messages.
    planner_input = roles["planner"].calls[0]
    assert len(planner_input) == 1
    assert planner_input[0].role == "user"
    assert _contents(planner_input)[0].text == task
    assert [c.text for c in _contents(roles["builder"].calls[0]) if c.type == "text"] == [
        'Files: ["crew/roles.py"]\nplanner did its part'
    ]
    assert [c.text for c in _contents(roles["reviewer"].calls[0]) if c.type == "text"] == [
        "builder did its part",
        f"Verified task branch: {orch_mod.tools.task_branch_name(None, task)}. "
        f"Review only PR #42 at head {'a' * 40}. If the head moved, stop and report it.",
    ]
    assert [c.text for c in _contents(roles["merger"].calls[0]) if c.type == "text"] == [
        "reviewer did its part"
    ]
    # One fresh session per agent — no session is shared across roles.
    sessions = [roles[name].sessions[0] for name in ("planner", "builder", "reviewer", "merger")]
    assert len(set(map(id, sessions))) == 4


def test_next_agent_gets_matched_call_and_result_pair(monkeypatch):
    """The previous agent's tool transcript reaches the next agent as
    a matched call+result pair — never an orphan function_result.

    An orphan output is exactly what 400s under chaining ("No tool
    call found for function call output"). The explicit sequence in
    run_task passes the previous response's messages verbatim; only
    the agents are fake.
    """
    orch_mod = require_crew("orchestration")
    config_mod = require_crew("config")
    monkeypatch.setattr(orch_mod, "_verify_builder_pr", lambda repo, branch: orch_mod.tools.TaskPR(branch, 42, "a" * 40))
    roles = {
        "planner": FakeAgent([_pair_response()], name="planner"),
        "builder": FakeAgent([_tool_response("got it")], name="builder"),
        "reviewer": FakeAgent([_text_response("ok")], name="reviewer"),
        "merger": FakeAgent([_text_response("done")], name="merger"),
    }
    monkeypatch.setattr(orch_mod, "spent_usd", lambda: 0.0)
    config = config_mod.CrewConfig(foundry_project_endpoint=PROJECT_ENDPOINT)
    outputs = asyncio.run(orch_mod.run_task(roles, "[prepare] do the thing", config))
    assert [str(o) for o in outputs] == ['Files: ["crew/roles.py"]\nplan is ready', "got it", "ok", "done"]
    assert len(roles["builder"].calls) == 1
    received = _contents(roles["builder"].calls[0])
    calls = {c.call_id for c in received if c.type == "function_call"}
    results = {c.call_id for c in received if c.type == "function_result"}
    assert calls == {"call_1"}
    assert results == {"call_1"}
    assert results <= calls  # no orphan output: the 400 condition
    assert any(c.type == "text" and c.text.endswith("plan is ready") for c in received)


def test_next_agent_gets_only_the_previous_response(monkeypatch):
    """The sequence passes response messages, not the full
    conversation: the receiver never sees the original task."""
    orch_mod = require_crew("orchestration")
    config_mod = require_crew("config")
    monkeypatch.setattr(orch_mod, "_verify_builder_pr", lambda repo, branch: orch_mod.tools.TaskPR(branch, 42, "a" * 40))
    roles = {
        "planner": FakeAgent([_pair_response()], name="planner"),
        "builder": FakeAgent([_tool_response("got it")], name="builder"),
        "reviewer": FakeAgent([_text_response("ok")], name="reviewer"),
        "merger": FakeAgent([_text_response("done")], name="merger"),
    }
    monkeypatch.setattr(orch_mod, "spent_usd", lambda: 0.0)
    config = config_mod.CrewConfig(foundry_project_endpoint=PROJECT_ENDPOINT)
    asyncio.run(orch_mod.run_task(roles, "[prepare] do the thing", config))
    received = roles["builder"].calls[0]
    assert len(received) == 3  # call, result, text — nothing else
    assert not any("do the thing" in (c.text or "") for c in _contents(received))


def test_roles_are_four_chained_agents_no_manager():
    """build_roles returns the four pipeline roles on the framework
    default store — no store=False, no manager agent."""
    roles_mod = require_crew("roles")
    config_mod = require_crew("config")
    roles = roles_mod.build_roles(
        config_mod.CrewConfig(foundry_project_endpoint=PROJECT_ENDPOINT)
    )
    assert set(roles) == {"planner", "builder", "reviewer", "merger"}
    for name, agent in roles.items():
        assert agent.default_options.get("store") is not False, name


@pytest.mark.parametrize("planner_reply, reason, detail", [
    (_pair_response(result="Error: Function failed.", path="README.md"),
     "planner_unverified", "README.md"),
    (_pair_response(result=None, path="missing.py", exception=FileNotFoundError("missing file")),
     "planner_unverified", "read_file('missing.py'): missing file"),
    (_pair_response(path="README.md"), "planner_unverified", "crew/roles.py"),
    (_pair_response(), "builder_no_pr", "valid PR number"),
])
def test_gate_stalls_and_reports_without_running_later_agents(
    monkeypatch, tmp_path, planner_reply, reason, detail,
):
    main = require_crew("__main__")
    tools = require_crew("tools")
    ledger = main.Ledger(tmp_path / "ledger.jsonl")
    config = main.CrewConfig(ledger_path=str(ledger.path))
    roles = {
        "planner": FakeAgent([planner_reply]),
        "builder": FakeAgent([_tool_response("I opened PR #123")]),
        "reviewer": FakeAgent([]),
        "merger": FakeAgent([]),
    }
    monkeypatch.setattr(main, "build_roles", Mock(return_value=roles))
    monkeypatch.setattr(main, "ensure_task_branch", Mock(return_value="crew/task-126"))
    monkeypatch.setattr(main, "report_stalled", stalled := Mock())
    monkeypatch.setattr(main, "comment_on_task_issue", comment := Mock())
    # The stall-fix proposal is not under test here; the real path
    # is covered by test_stall_fix_handoff.
    monkeypatch.setattr(main, "stall_fix_source", lambda *a, **k: None)
    monkeypatch.setattr(main, "close_task_issue", Mock())
    monkeypatch.setattr(main, "tag_task_stalled", Mock())
    monkeypatch.setattr(flow := require_crew("orchestration"), "_capture_builder_head", AsyncMock())
    monkeypatch.setattr(flow, "_ACTIVE", Mock(get=Mock(return_value=SimpleNamespace(head="a" * 40, check=lambda: None))))
    monkeypatch.setattr(tools, "list_open_prs", listing := Mock(return_value='[{"title":"No number"}]'))

    assert main.run_one_task(config, ledger, "change the repo", issue_number=126) == 1
    assert ledger.entries()[-2]["event"] == "task_stalled"
    assert ledger.entries()[-2]["reason"] == reason
    assert detail in stalled.call_args.args[2]
    assert bool(roles["builder"].calls) == (reason == "builder_no_pr")
    if reason == "builder_no_pr":
        listing.assert_called_once_with(config.repo, head="crew/task-126")
    else:
        listing.assert_not_called()
    assert not roles["reviewer"].calls and not roles["merger"].calls
    comment.assert_not_called()


def test_builder_gate_checks_open_pr_matches_committed_head(monkeypatch):
    flow = require_crew("orchestration")
    tools = require_crew("tools")
    branch = "crew/task-126"
    head = "a" * 40
    worker = SimpleNamespace(head=head)
    monkeypatch.setattr(flow, "_ACTIVE", Mock(get=Mock(return_value=worker)))
    monkeypatch.setattr(tools, "_run", compare := Mock(return_value="1"))
    monkeypatch.setattr(tools, "list_open_prs", Mock(return_value='[{"number":42}]'))
    pr = dict(headRefOid=head, headRefName=branch, baseRefName="main", state="OPEN", isCrossRepository=False)
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=pr))
    assert flow._verify_builder_pr(tools.ALLOWED_REPO, branch) == tools.TaskPR(branch, 42, head)
    compare.assert_called_once_with([
        'gh', 'api', '--hostname', 'github.com',
        f'repos/{tools.ALLOWED_REPO}/compare/main...{head}', '--jq', '.ahead_by',
    ], raw_stdout=True)
    compare.return_value = '0'
    with pytest.raises(RuntimeError, match='No task commit'):
        flow._verify_builder_pr(tools.ALLOWED_REPO, branch)
    pr["headRefOid"] = "b" * 40
    with pytest.raises(RuntimeError, match="does not match the pushed task commit"):
        flow._verify_builder_pr(tools.ALLOWED_REPO, branch)
    worker.head = None
    with pytest.raises(RuntimeError, match="did not report a clean task head"):
        flow._verify_builder_pr(tools.ALLOWED_REPO, branch)


def test_later_task_uses_saved_lesson(tmp_path, monkeypatch):
    main = require_crew("__main__")
    config = main.CrewConfig(ledger_path=str(tmp_path / "ledger.jsonl"))
    ledger = main.Ledger(config.ledger_path)
    correction, rationale = "Use the offline fixture", "CI has no credentials"
    paths = []

    class Planner(FakeAgent):
        async def run(self, messages, *, session):
            response = await super().run(messages, session=session)
            if len(self.calls) == 1:
                ledger.record_lesson(config.repo, "offline", correction, rationale)
            # Deliberately do not repeat the lesson in the handoff.
            return response

    class Builder(FakeAgent):
        async def run(self, messages, *, session):
            response = await super().run(messages, session=session)
            texts = [c.text for c in _contents(messages) if c.type == "text"]
            paths.append("offline fixture" if any(
                correction in text and rationale in text for text in texts
            ) else "default fixture")
            return response

    roles = {
        "planner": Planner([_pair_response("plan")] * 2),
        "builder": Builder([_tool_response("built")] * 2),
        "reviewer": FakeAgent([_text_response("review")] * 2),
        "merger": FakeAgent([_text_response("not shipped")] * 2),
    }
    # No approval means a deliberate stall; none of the roles call GitHub.
    monkeypatch.setattr(main, "ensure_task_branch", lambda branch, path: branch)
    monkeypatch.setattr(main, "build_roles", lambda cfg: roles)
    monkeypatch.setattr(main, "report_stalled", lambda *args, **kwargs: "mock URL")
    orch_mod = require_crew("orchestration")
    monkeypatch.setattr(orch_mod, "spent_usd", lambda: 0.0)
    # The builder gate and the CI wait are not what this test exercises:
    # verify the fake PR and report no blockers, like the run_task tests.
    monkeypatch.setattr(
        orch_mod, "_verify_builder_pr",
        lambda repo, branch: orch_mod.tools.TaskPR(branch, 42, "a" * 40),
    )
    monkeypatch.setattr(orch_mod, "_wait_for_checks", AsyncMock(return_value=[]))
    assert main.run_one_task(config, ledger, "[prepare] First task") == 1
    assert main.run_one_task(config, main.Ledger(config.ledger_path), "[prepare] Later task") == 1
    assert paths == ["default fixture", "offline fixture"]
    planner_context = roles["planner"].calls[1][-1].contents[0].text
    builder_context = roles["builder"].calls[1][-1].contents[0].text
    assert planner_context == builder_context
    assert planner_context.startswith("Repo lessons (advisory):")
    assert correction in planner_context and rationale in planner_context
    for role in ("reviewer", "merger"):
        assert all("Repo lessons" not in (c.text or "") for c in _contents(roles[role].calls[1]))
