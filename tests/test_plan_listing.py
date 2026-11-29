"""Planner file listing: the planner lists the real file tree before planning.

Regression: the planner kept stalling runs by inventing files that do
not exist (src/crew/tools.py, tests/test_tools.py, crew/workflow.py,
crew/loop.py, tests/test_loop.py, tests/test_orchestration.py). The
#126 fail-fast gate caught each invention after the fact and killed
the run — a tripwire, not a cure. The cure is a listing tool: the
planner calls list_repo_files first and declares Files: only from
that listing, and the gate rejects a path that is not in the listing.

All model calls are faked; no network.
"""

from __future__ import annotations

import json
import re
from unittest.mock import Mock

from agent_framework import AgentResponse, Content, Message

import pytest

from conftest import require_crew


@pytest.fixture
def tools_mod():
    return require_crew("tools")


def _plan_response(*, listing=None, reads=(), files, list_exception=None,
                   read_exceptions=None):
    """A planner turn: an optional list_repo_files call, read_file calls,
    then the Files: text. Mirrors test_sequential._pair_response."""
    messages = []
    n = 0

    def call(name, arguments):
        nonlocal n
        n += 1
        return f"call_{n}", Message(role="assistant", contents=[
            Content.from_function_call(
                call_id=f"call_{n}", name=name, arguments=arguments,
            ),
        ])

    def result(call_id, value, exception):
        return Message(role="tool", contents=[
            Content.from_function_result(
                call_id=call_id, result=value, exception=exception,
            ),
        ])

    if listing is not None or list_exception is not None:
        cid, msg = call("list_repo_files", {})
        messages.append(msg)
        messages.append(result(cid, listing, list_exception))
    for path in reads:
        exc = (read_exceptions or {}).get(path)
        cid, msg = call("read_file", {"path": path})
        messages.append(msg)
        messages.append(result(cid, None if exc is not None else "file contents", exc))
    messages.append(Message(role="assistant", contents=[
        Content.from_text(f"Files: {json.dumps(files)}\nplan is ready"),
    ]))
    return AgentResponse(messages=messages, response_id="resp-plan")


def test_list_repo_files_returns_tracked_files(tools_mod, monkeypatch):
    run = Mock(return_value="crew/tools.py\ntests/test_tools_scope.py\n")
    monkeypatch.setattr(tools_mod, "_run", run)

    assert tools_mod.list_repo_files() == "crew/tools.py\ntests/test_tools_scope.py\n"
    run.assert_called_once_with(["git", "ls-files"], raw_stdout=True)


def test_list_repo_files_in_read_and_all_tools(tools_mod):
    assert "list_repo_files" in [t.name for t in tools_mod.READ_TOOLS]
    assert "list_repo_files" in [t.name for t in tools_mod.ALL_TOOLS]


def test_planner_instruction_lists_files_first():
    """The planner lists the tree before planning and declares Files:
    only from that listing — a path not in the listing is never
    declared and never read."""
    roles_mod = require_crew("roles")
    text = re.sub(r"\s+", " ", roles_mod._PLANNER_INSTRUCTIONS)
    assert "call list_repo_files to list the tracked files" in text
    assert "Declare Files: only from that listing" in text
    assert "never declared and never read" in text
    # The old read-first rule survives: every file to change is read.
    assert "read every file to change with read_file" in text


def test_gate_accepts_listed_and_read_plan():
    orch_mod = require_crew("orchestration")
    response = _plan_response(
        listing="crew/roles.py\ncrew/tools.py\n",
        reads=("crew/roles.py", "crew/tools.py"),
        files=["crew/roles.py", "crew/tools.py"],
    )
    assert orch_mod._plan_read_problem(response) is None


def test_gate_rejects_path_missing_from_listing():
    """A declared path that is not in the listing fails fast with the
    path named — even when the read succeeded, because a read can
    succeed on an untracked file that exists on disk."""
    orch_mod = require_crew("orchestration")
    response = _plan_response(
        listing="crew/roles.py\n",
        reads=("crew/roles.py", "crew/new.py"),
        files=["crew/roles.py", "crew/new.py"],
    )
    problem = orch_mod._plan_read_problem(response)
    assert problem is not None
    assert "crew/new.py" in problem
    assert "repo file listing" in problem


def test_gate_without_listing_keeps_read_verification():
    """No listing call: the old behavior stands — a declared path must
    have been read successfully."""
    orch_mod = require_crew("orchestration")
    assert orch_mod._plan_read_problem(_plan_response(
        reads=("crew/roles.py",), files=["crew/roles.py"],
    )) is None
    problem = orch_mod._plan_read_problem(_plan_response(
        reads=("crew/roles.py",), files=["crew/roles.py", "crew/tools.py"],
    ))
    assert problem is not None
    assert "crew/tools.py" in problem
    assert "did not verify" in problem


def test_gate_failed_read_still_fails_fast():
    """The existing fail-fast behavior for a failed read is unchanged."""
    orch_mod = require_crew("orchestration")
    response = _plan_response(
        listing="crew/roles.py\n",
        reads=("crew/roles.py",),
        files=["crew/roles.py"],
        read_exceptions={"crew/roles.py": FileNotFoundError("no such file")},
    )
    problem = orch_mod._plan_read_problem(response)
    assert problem is not None
    assert "crew/roles.py" in problem


def test_gate_failed_listing_fails_fast():
    orch_mod = require_crew("orchestration")
    response = _plan_response(
        files=["crew/roles.py"],
        list_exception=RuntimeError("git ls-files failed"),
    )
    problem = orch_mod._plan_read_problem(response)
    assert problem is not None
    assert "list_repo_files" in problem
