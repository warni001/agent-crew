"""Planner file listing: the planner lists the real file tree before planning.

Regression: the planner kept stalling runs by inventing files that do
not exist (src/crew/tools.py, tests/test_tools.py, crew/workflow.py,
crew/loop.py, tests/test_loop.py, tests/test_orchestration.py). The
#126 fail-fast gate caught each invention after the fact and killed
the run — a tripwire, not a cure. The cure is a listing tool: the
planner calls list_repo_files first and declares existing edits from
that listing. Only an explicit create entry may name a new file.

All model calls are faked; no network.
"""

from __future__ import annotations

import json
import re
from unittest.mock import Mock

from agent_framework import AgentResponse, Content, Message

import pytest

from conftest import require_crew
from test_sequential import _BEHAVIOR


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
        Content.from_text(f"Files: {json.dumps(files)}\nplan is ready{_BEHAVIOR}"),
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


def test_role_trigger_loads_only_its_own_skill(tmp_path, monkeypatch):
    roles_mod = require_crew("roles")
    monkeypatch.setattr(roles_mod, "__file__", str(tmp_path / "crew" / "roles.py"))
    monkeypatch.setattr(roles_mod, "_IMAGE_ASSETS", tmp_path / "image")
    paths = {}
    for role in ("builder", "reviewer", "planner", "merger"):
        path = tmp_path / "skills" / role / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(f"Procedure for {role}: {{literal braces}}", encoding="utf-8")
        paths[role] = path
    for role in paths:
        instructions = roles_mod._role_instructions(role)
        assert instructions.startswith(f"Procedure for {role}: {{literal braces}}")
        assert all(f"Procedure for {other}" not in instructions for other in paths if other != role)
    paths["builder"].write_text("Revised builder procedure", encoding="utf-8")
    assert roles_mod._role_instructions("builder").startswith("Revised builder procedure")
    with pytest.raises(ValueError, match="Unknown role"):
        roles_mod._role_instructions("run builder")
    paths["builder"].unlink()
    with pytest.raises(OSError, match=re.escape(str(paths["builder"]))):
        roles_mod._role_instructions("builder")


def test_planner_instruction_lists_files_first():
    roles_mod = require_crew("roles")
    text = re.sub(r"\s+", " ", roles_mod._role_instructions("planner"))
    assert "call list_repo_files to list the tracked files" in text
    assert "For existing targets, use their exact paths from the listing and read every file to change with read_file" in text
    assert 'Files: ["crew/roles.py", {"create": "skills/planner/SKILL.md"}]' in text
    assert "declare it with a create entry and do not try to read it" in text


@pytest.mark.parametrize("no_edit_ship", [False, True])
def test_gate_empty_list_requires_no_edit_ship(no_edit_ship):
    orch_mod = require_crew("orchestration")
    check = orch_mod._plan_read_problem
    assert (check(_plan_response(files=[]), no_edit_ship=no_edit_ship) is None) == no_edit_ship
    assert "JSON array" in check(_plan_response(files={}), no_edit_ship=no_edit_ship)
    assert "did not verify" in check(_plan_response(files=["crew/roles.py"]), no_edit_ship=no_edit_ship)


def test_no_edit_gate_rejects_failed_read_and_verified_edit():
    check = require_crew("orchestration")._plan_read_problem
    failed = _plan_response(files=[], reads=("missing.py",),
                            read_exceptions={"missing.py": FileNotFoundError("missing file")})
    assert "missing file" in check(failed, no_edit_ship=True)
    edit = _plan_response(files=["crew/roles.py"], reads=("crew/roles.py",))
    assert "requires Files: []" in check(edit, no_edit_ship=True)


def test_gate_accepts_listed_and_read_plan():
    orch_mod = require_crew("orchestration")
    response = _plan_response(
        listing="crew/roles.py\ncrew/tools.py\n",
        reads=("crew/roles.py", "crew/tools.py"),
        files=["crew/roles.py", "crew/tools.py"],
    )
    assert orch_mod._plan_read_problem(response) is None


def test_gate_accepts_new_skills_with_existing_edit(tmp_path, monkeypatch):
    orch_mod = require_crew("orchestration")
    monkeypatch.chdir(tmp_path)
    index = Mock(return_value="crew/roles.py\0")
    monkeypatch.setattr(orch_mod.tools, "_run", index)
    response = _plan_response(
        listing="crew/roles.py\n",
        reads=("crew/roles.py",),
        files=["crew/roles.py", {"create": "skills/planner/SKILL.md"}, {"create": "skills/builder/SKILL.md"}],
    )
    assert orch_mod._plan_read_problem(response) is None
    index.assert_called_once_with(["git", "ls-files", "-z"], raw_stdout=True)


@pytest.mark.parametrize("listed, reads, diagnostic", [
    ("crew/roles.py\n", ("crew/roles.py",), "repo file listing"),
    ("crew/roles.py\n", ("crew/roles.py", "crew/new.py"), "repo file listing"),
    ("crew/roles.py\ncrew/new.py\n", ("crew/roles.py",), "did not verify"),
])
def test_gate_requires_listing_membership_and_read_for_edits(listed, reads, diagnostic):
    orch_mod = require_crew("orchestration")
    problem = orch_mod._plan_read_problem(_plan_response(
        listing=listed, reads=reads, files=["crew/roles.py", "crew/new.py"],
    ))
    assert "crew/new.py" in problem
    assert diagnostic in problem


@pytest.mark.parametrize("path, diagnostic", [
    ("../outside.md", "repo-relative"),
    ("/outside.md", "repo-relative"),
    ("external/new.md", "outside the repo checkout"),
    (".github/workflows/new.yml", "human-only"),
    ("workflow-alias/new.yml", "human-only"),
    (".git/new", "human-only"),
    ("existing.md", "already exists"),
    ("tracked.md", "tracked"),
])
def test_gate_rejects_invalid_create_targets(tmp_path, monkeypatch, path, diagnostic):
    orch_mod = require_crew("orchestration")
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.chdir(root)
    (root / "external").symlink_to(tmp_path, target_is_directory=True)
    (root / "workflow-alias").symlink_to(root / ".github/workflows", target_is_directory=True)
    (root / "existing.md").touch()
    monkeypatch.setattr(orch_mod.tools, "_run", Mock(return_value="tracked.md\0"))
    problem = orch_mod._plan_read_problem(_plan_response(
        listing="", files=[{"create": path}],
    ))
    assert path in problem
    assert diagnostic in problem


@pytest.mark.parametrize("entry", [{"create": ""}, {"create": "new.md", "edit": "old.md"}, 42])
def test_gate_rejects_malformed_file_entries(entry):
    orch_mod = require_crew("orchestration")
    problem = orch_mod._plan_read_problem(_plan_response(listing="", files=[entry]))
    assert "Invalid Files entry" in problem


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


def test_gate_rejections_carry_codes_and_targets():
    """Every plan-gate rejection carries the code and target the gate
    assigned from its own logic, so the router can sign the failure:
    plan_no_files for an empty/missing Files list, plan_off_scope
    for the wrong files or approach, plan_incomplete for a missing
    or malformed required part. The target is the file or plan part
    at fault."""
    orch_mod = require_crew("orchestration")
    check = orch_mod._plan_read_problem

    # Empty Files list: nothing to change.
    problem = check(_plan_response(files=[]))
    assert problem.code == "plan_no_files" and problem.target == "Files"

    # A file not in the repo listing: the wrong file.
    problem = check(_plan_response(
        listing="crew/roles.py\n", reads=("crew/roles.py",),
        files=["crew/roles.py", "crew/tools.py"],
    ))
    assert problem.code == "plan_off_scope" and problem.target == "crew/tools.py"

    # A file in the listing but never read: not verified.
    problem = check(_plan_response(
        listing="crew/roles.py\ncrew/tools.py\n", reads=("crew/roles.py",),
        files=["crew/roles.py", "crew/tools.py"],
    ))
    assert problem.code == "plan_off_scope" and problem.target == "crew/tools.py"

    # A malformed Files entry: not a path or a create object.
    problem = check(_plan_response(listing="", files=[42]))
    assert problem.code == "plan_incomplete" and problem.target == "Files"

    # A human-only path: workflows are not the crew's to change.
    problem = check(_plan_response(listing="", files=[{"create": ".github/workflows/new.yml"}]))
    assert problem.code == "plan_off_scope" and problem.target == ".github/workflows/new.yml"

    # A failed read: the plan is incomplete, and the target is the
    # file that could not be read.
    problem = check(_plan_response(
        listing="crew/roles.py\n", reads=("crew/roles.py",),
        files=["crew/roles.py"],
        read_exceptions={"crew/roles.py": FileNotFoundError("no such file")},
    ))
    assert problem.code == "plan_incomplete" and problem.target == "crew/roles.py"


@pytest.mark.parametrize("behavior, diagnostic", [
    ("", "missing Gherkin"),
    (_BEHAVIOR.split("\n\n")[0], "section has 1 Scenario block"),
    (_BEHAVIOR.replace("Scenario: Missing PR", "Scenario Outline: Missing PR"),
     "section has 1 Scenario block"),
    (_BEHAVIOR.replace("Then 1 PR is opened", "    \"\"\""), "invalid Gherkin"),
    (_BEHAVIOR.replace("Scenario: Missing PR", "Scenario: Do not record a review")
     .replace("Then the reviewer does not record a review", "Then notify the operator with a status of 0"),
     "no negative case"),
    (_BEHAVIOR.replace("Given the repo at main", "Given PR 42 is open")
     .replace("Then 1 PR is opened", "Then it handles failures gracefully"),
     "Scenario 1 has no concrete value"),
])
def test_behavior_rejections_carry_plan_incomplete_and_behavior_target(behavior, diagnostic):
    check = require_crew("orchestration")._behavior_problem
    problem = check('Files: ["crew/roles.py"]\nplan is ready' + behavior)
    assert problem is not None
    assert problem.code == "plan_incomplete" and problem.target == "Behavior"
    assert diagnostic in problem


@pytest.mark.parametrize("second_when, expected", [
    ("    When the reviewer runs\n", None),
    ("", "Behavior: Scenario 2 has no When step"),
])
def test_behavior_counts_multiline_scenarios(second_when, expected):
    check = require_crew("orchestration")._behavior_problem
    text = (
        "Behavior:\n"
        "  Scenario: Open a PR\n"
        "    Given the repo at main\n"
        "    When the crew runs the task\n"
        "    Then 1 PR is opened\n"
        "  Scenario: Missing PR\n"
        "    Given no open PR\n"
        + second_when +
        "    Then the reviewer does not record a review\n"
        "Grants: []\n"
    )
    assert check(text) == expected


def test_grants_rejection_carries_plan_incomplete_and_grants_target():
    """A malformed Grants or GrantReasons line is plan_incomplete
    with the target "Grants" — the plan part at fault — so the
    router can sign it and the planner re-plans."""
    orch_mod = require_crew("orchestration")

    def text_plan(text):
        return AgentResponse(messages=[Message(role="assistant", contents=[
            Content.from_text(text),
        ])], response_id="resp-plan")

    problem = orch_mod._plan_read_problem(
        text_plan("Files: []\nGrants: not-json\n"), no_edit_ship=True)
    assert problem is not None
    assert problem.code == "plan_incomplete" and problem.target == "Grants"
    problem = orch_mod._plan_read_problem(
        text_plan("Files: []\nGrantReasons: not-json\n"), no_edit_ship=True)
    assert problem is not None
    assert problem.code == "plan_incomplete" and problem.target == "Grants"
