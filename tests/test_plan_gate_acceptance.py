from pytest_bdd import given, parsers, scenarios, then, when

from crew.orchestration import _plan_read_problem
from test_sequential import _BEHAVIOR, _pair_response

scenarios("features/plan_gate.feature")


@given("a verified file plan with two complete multiline scenarios", target_fixture="plan")
@given(parsers.parse('a verified file plan with "{defect}"'), target_fixture="plan")
def file_plan(defect=None):
    behavior = _BEHAVIOR
    positive = "Then 1 PR is opened"
    negative = "Then the reviewer does not record a review"
    if defect == "no behavior section":
        behavior = ""
    elif defect == "no Feature line":
        behavior = "\n".join(
            line for line in behavior.splitlines()
            if not line.strip().startswith("Feature:")
        )
    elif defect == "one scenario":
        behavior = behavior.split("\n\n")[0]
    elif defect == "one scenario and one outline":
        behavior = behavior.replace("Scenario: Missing PR", "Scenario Outline: Missing PR")
    elif defect == "malformed Gherkin":
        behavior = behavior.replace(positive, '    """')
    elif defect and defect.startswith("missing "):
        step = defect.removeprefix("missing ")
        first, second = behavior.split("\n\n")
        behavior = first + "\n\n" + "\n".join(
            line for line in second.splitlines() if not line.lstrip().startswith(step + " ")
        )
    elif defect in ("no negative case", "negation only in a title"):
        behavior = behavior.replace(negative, "Then 0 reviews are recorded")
        if defect == "negation only in a title":
            behavior = behavior.replace("Missing PR", "Do not record a review")
    elif defect == "a literal only in setup":
        behavior = behavior.replace("Given the repo at main", "Given PR 42 is open")
        behavior = behavior.replace(positive, "Then delivery is handled")
    elif defect is not None:
        raise ValueError(defect)
    return _plan_with_behavior(behavior)


def _plan_with_behavior(behavior):
    plan = _pair_response()
    # The plan is "{behavior}\nFiles: ...\n{detail}"; swap the
    # Behavior block, keeping the Files list and work detail.
    rest = str(plan)[len(_BEHAVIOR.strip()):]
    plan.messages[-1].contents[0].text = behavior.strip() + rest
    return plan


def _plan_with_command(span):
    behavior = _BEHAVIOR.replace(
        "When the crew runs the task", f"When the builder runs `{span}`")
    return _plan_with_behavior(behavior)


def _plan_with_note(note):
    # A span that cannot live in a Behavior step: a When step is one
    # line, so a command spanning two lines goes in the work detail
    # after the Files list instead. The executability check scans the
    # whole plan text, so the span still reaches the gate.
    plan = _pair_response()
    plan.messages[-1].contents[0].text = str(plan) + "\n" + note
    return plan


@given("a plan calling across two lines for git status and env", target_fixture="plan")
def file_plan_multiline():
    return _plan_with_note("1. Check the repo with `git status\nenv` before editing.")


@given("a plan calling across two lines for env and pwd", target_fixture="plan")
def file_plan_multiline_no_spaces():
    return _plan_with_note("1. Check the env with `env\npwd` before editing.")


@given(parsers.parse('a verified file plan with disallowed command "{command}"'), target_fixture="plan")
@given(parsers.parse("a plan calling for {command}"), target_fixture="plan")
def file_plan_command(command):
    return _plan_with_command(command)


@given(parsers.parse('a verified file plan quoting helper signature "{span}"'), target_fixture="plan")
def file_plan_signature(span):
    return _plan_with_command(span)


@given(parsers.parse('a verified file plan quoting counting key "{span}"'), target_fixture="plan")
def file_plan_counting_key(span):
    return _plan_with_command(span)


@given(parsers.parse('a verified file plan with non-builder tool "{name}"'), target_fixture="plan")
def file_plan_non_builder_tool(name):
    return _plan_with_command(name)


@given("a verified file plan with allowed commands and tools", target_fixture="plan")
def file_plan_allowed():
    behavior = _BEHAVIOR.replace(
        "When the crew runs the task",
        "When the builder runs `git diff` and calls `git_diff`")
    return _plan_with_behavior(behavior)


@when("the plan gate checks the plan", target_fixture="problem")
def check(plan):
    return _plan_read_problem(plan)


@then("the plan is accepted")
@then('the executability check returns "None"')
def accepted(problem):
    assert problem is None


@then(parsers.parse('the gate rejects Behavior as "{code}" with "{diagnostic}"'))
def rejected(problem, code, diagnostic):
    assert problem is not None
    assert (problem.code, problem.target) == (code, "Behavior")
    assert diagnostic in problem


@then(parsers.parse('the gate rejects the plan as "plan_unexecutable" for "{span}"'))
def rejected_unexecutable(problem, span):
    assert problem is not None
    assert problem.code == "plan_unexecutable"
    assert problem.target == span
    assert span in problem


@then('the gate rejects the plan as "plan_unexecutable" for a command spanning two lines')
def rejected_multiline(problem):
    # A literal newline cannot appear in the quoted step text, so the
    # target is asserted directly: the whole multiline span.
    assert problem is not None
    assert problem.code == "plan_unexecutable"
    assert problem.target == "git status\nenv"


@then('the gate rejects the plan as "plan_unexecutable" for a multiline command with no spaces')
def rejected_multiline_no_spaces(problem):
    # A literal newline cannot appear in the quoted step text, so the
    # target is asserted directly: the whole multiline span.
    assert problem is not None
    assert problem.code == "plan_unexecutable"
    assert problem.target == "env\npwd"


@then('the gate rejects the plan as "plan_unexecutable" for a command with a backtick inside quotes')
def rejected_quoted_backtick(problem):
    # The span carries double quotes, which the quoted step capture
    # keeps escaped, so the target is asserted directly.
    assert problem is not None
    assert problem.code == "plan_unexecutable"
    assert problem.target == 'git log --grep="x `y` z"'
