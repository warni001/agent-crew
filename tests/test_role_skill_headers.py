"""Each role skill states its role, goal, and constraints up front.

The header is the first thing in the file: a `Role:` line, a `Goal:` line,
then a `Constraints:` block of one or more bullets. The test asserts that
shape — the property the issue requires — not the exact words. The words
are the skill author's; the shape is the contract. The merger's Goal line
must additionally state the delivery-reporting outcome it is judged on.
"""
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
ROLES = ("planner", "builder", "reviewer", "merger", "auditor", "diagnosis")


def _header_lines(role: str) -> tuple[str, str, list[str]]:
    """The Role line, Goal line, and Constraints bullets at the top of a skill."""
    lines = (REPO_ROOT / "skills" / role / "SKILL.md").read_text().splitlines()
    assert lines[0].startswith("Role: ") and lines[0][len("Role: "):].strip(), (
        f"{role} skill must start with a non-empty Role: line"
    )
    assert lines[1].startswith("Goal: ") and lines[1][len("Goal: "):].strip(), (
        f"{role} skill must state its Goal on the second line"
    )
    assert lines[2] == "Constraints:", (
        f"{role} skill must have a Constraints: block after the Goal line"
    )
    bullets = []
    for line in lines[3:]:
        if line.startswith("- "):
            bullets.append(line[len("- "):])
        else:
            break
    assert any(bullet.strip() for bullet in bullets), (
        f"{role} skill must list at least one constraint"
    )
    return lines[0], lines[1], bullets


@pytest.mark.parametrize("role", ROLES)
def test_role_skill_starts_with_header(role):
    _header_lines(role)


def test_header_rejects_blank_constraint(tmp_path, monkeypatch):
    skill = tmp_path / "skills" / "auditor" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("Role: Auditor\nGoal: Give a prescription\nConstraints:\n- \n", encoding="utf-8")
    monkeypatch.setitem(_header_lines.__globals__, "REPO_ROOT", tmp_path)

    with pytest.raises(AssertionError, match="must list at least one constraint"):
        _header_lines("auditor")


def test_merger_goal_states_delivery_reporting():
    _, goal, _ = _header_lines("merger")
    assert "report" in goal.lower(), (
        "merger Goal must state the delivery-reporting outcome it is judged on"
    )
