from pytest_bdd import given, parsers, scenarios, then, when

scenarios("features/diagnostic_skill_headers.feature")


@given(parsers.parse("the {role} skill file"), target_fixture="skill_file")
def skill_file(repo_root, role):
    return repo_root / "skills" / role / "SKILL.md"


@when("the file is read", target_fixture="lines")
def read_skill(skill_file):
    return skill_file.read_text(encoding="utf-8").splitlines()


@then(parsers.parse('it starts with "{role_line}", a "Goal:" line, and a bulleted "Constraints:" block'))
def check_header(lines, role_line):
    assert lines and lines[0] == role_line
    assert len(lines) >= 4
    assert lines[1].startswith("Goal: ") and lines[1][len("Goal: "):].strip()
    assert lines[2] == "Constraints:"
    assert lines[3].startswith("- ") and lines[3][2:].strip()


@then(
    "the goal calls for a prescription on a verified builder failure that determines "
    "whether the test, plan, or implementation should change, using the behavior "
    "description as the authority"
)
def auditor_goal(lines):
    goal = lines[1].lower()
    assert "prescription on a verified builder failure" in goal
    assert "whether the test, plan, or implementation should change" in goal
    assert "behavior description as the authority" in goal


@then("the goal calls for a verdict on whether stall evidence identifies a defect in the crew loop")
def diagnosis_goal(lines):
    assert "verdict on whether stall evidence identifies a defect in the crew loop" in lines[1].lower()


@then("the goal does not call for a non-null verdict without both a specific defect and a concrete code change")
def diagnosis_null_condition(lines):
    goal = lines[1].lower().replace("`", "")
    assert "return null unless" in goal
    condition = goal.split("return null unless", 1)[1]
    assert "evidence identifies a specific defect and a concrete code change" in condition
