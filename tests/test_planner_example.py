"""The planner skill's worked example must pass the plan gate.

The example is the single source: the test reads it out of
skills/planner/SKILL.md (the ```plan block) and runs it through
_plan_read_problem, with a read_file call + result for every file the
example names. If the gate or the example drifts, this fails.
"""
import json
import re
from pathlib import Path

from agent_framework import AgentResponse, Content, Message

from crew.orchestration import _plan_read_problem

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL = REPO_ROOT / "skills" / "planner" / "SKILL.md"


def _worked_example() -> str:
    """The example plan, extracted from the planner skill."""
    blocks = re.findall(r"```plan\n(.*?)```", SKILL.read_text(), re.DOTALL)
    assert len(blocks) == 1, (
        f"expected exactly one ```plan block in {SKILL}, found {len(blocks)}"
    )
    return blocks[0].strip()


def _example_files(example: str) -> list[str]:
    files_line = next(
        (line for line in example.splitlines() if line.startswith("Files: ")),
        None,
    )
    assert files_line is not None, "example plan must contain a Files: line"
    paths = json.loads(files_line.removeprefix("Files: "))
    assert isinstance(paths, list) and paths and all(isinstance(p, str) for p in paths)
    return paths


def _response_for(example: str) -> AgentResponse:
    """A planner turn that read every file the example names, then wrote it."""
    messages = []
    for i, path in enumerate(_example_files(example), 1):
        call_id = f"call_{i}"
        messages.append(Message(role="assistant", contents=[
            Content.from_function_call(
                call_id=call_id, name="read_file", arguments={"path": path},
            ),
        ]))
        messages.append(Message(role="tool", contents=[
            Content.from_function_result(
                call_id=call_id, result=(REPO_ROOT / path).read_text(), exception=None,
            ),
        ]))
    messages.append(Message(role="assistant", contents=[Content.from_text(example)]))
    return AgentResponse(messages=messages, response_id="resp-example")


def test_worked_example_files_exist():
    for path in _example_files(_worked_example()):
        assert (REPO_ROOT / path).is_file(), f"example names {path!r}, which does not exist"


def test_worked_example_passes_plan_gate():
    assert _plan_read_problem(_response_for(_worked_example())) is None
