"""The builder skill's worked example must parse as test decisions.

The example is the single source: the test reads it out of
skills/builder/SKILL.md (the ```builder-response block) and runs it
through _parse_test_decisions, with the failing set holding the node
the example names. If the example or the parser drifts, this fails.
"""
import re
from pathlib import Path

from crew.orchestration import _parse_test_decisions

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL = REPO_ROOT / "skills" / "builder" / "SKILL.md"
NODE = "tests/test_docs.py::test_deploy_sh_keeps_crew_image_and_env_capacities"


def _worked_example() -> str:
    """The example builder response, extracted from the builder skill."""
    blocks = re.findall(r"```builder-response\n(.*?)```", SKILL.read_text(), re.DOTALL)
    assert len(blocks) == 1, (
        f"expected exactly one ```builder-response block in {SKILL}, found {len(blocks)}"
    )
    return blocks[0].strip()


def _decision_lines(example: str) -> list[str]:
    return [line for line in example.splitlines() if line.startswith("Test decision: ")]


def test_worked_example_names_a_real_test():
    test_file, _, test_name = NODE.partition("::")
    assert (REPO_ROOT / test_file).is_file(), f"example names {test_file!r}, which does not exist"
    assert f"def {test_name}(" in (REPO_ROOT / test_file).read_text(), (
        f"example names {NODE!r}, which is not a test in {test_file}"
    )


def test_worked_example_decision_parses():
    example = _worked_example()
    assert "PR #435" in example, "example must name the PR it reports"
    assert len(_decision_lines(example)) == 1
    decisions = _parse_test_decisions(example, {NODE})
    assert decisions == {
        NODE: "update test — the assertion pins the superseded claim that a "
        "re-run never downgrades a CLI-raised capacity; the audit prescribes "
        "pinning the corrected claim instead"
    }


def test_worked_example_decision_ignored_for_a_passing_test():
    # A decision line only counts when the named test actually failed.
    assert _parse_test_decisions(_worked_example(), set()) == {}
