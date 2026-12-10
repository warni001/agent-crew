"""Acceptance: the plan's Behavior section comes first (#410).

The planner writes the Gherkin contract, then the Files list and
the work detail that satisfies it. The gate accepts Behavior-first
order and rejects a plan whose Behavior section follows the work
detail, with the new code `plan_behavior_last`. Every existing
gate check is unchanged in substance.
"""

from pytest_bdd import given, scenarios, then, when

from crew.orchestration import _plan_read_problem
from test_planner_example import _worked_example
from test_sequential import _BEHAVIOR, _pair_response

scenarios("features/behavior_first_plan.feature")

# The #408 Plan 1 scenarios, verbatim from the "Plan 1 — amended plan
# after plan gate rejection" comment on issue #408. The Files list is
# reduced to a verifiable target — the original create targets now
# exist on main — and the work detail is a single line; the scenarios
# themselves are unchanged.
_BEHAVIOR_408 = """Behavior:
  Feature: Brittle-test tail re-expressed as behavior

  Scenario: Verify-only string takes the #399 pattern
    Given verification findings send the flow back to the planner and the flow reaches the merger
    When the fake merger returns different text
    Then the final summary identifies "merger" without pinning the reply text

  Scenario: Verify-only call counts carry their guard
    Given the verification-findings and invalid-declaration paths
    When you inspect the scoped planner and builder call counts
    Then all 3 count assertions explain the extra work they reject

  Scenario: Settlement asserts are exclusive
    Given the 3 existing settlement tests pass with normal ledger readbacks
    When the readbacks include both task_finished and task_stalled
    Then all 3 tests fail at their terminal exclusivity assertions

  Scenario: Partition list takes the subset pattern
    Given the shell audit queries both issue partitions
    When the query trace records each queried partition only once
    Then the existing test still passes with "shell-371" and "shell-372" in the trace

  Scenario: Untouched baseline sites resolved
    Given the scoped heartbeat, handoff, lesson, shipping, and sandbox assertions
    When you review each site in its enclosing test
    Then each site checks behavior or documents its exact guard, including "1 distinct audited head"

  Scenario: Missed inventory sites resolved
    Given the scoped shipping and plan-comment assertions
    When you inspect the retained exact checks
    Then the guard comments explain the merge PUT at call 11, the 2 or 3 PR views, the 2 findings, and the 1, 3, and 4 comment posts

  Scenario: Deliberate keeps untouched
    Given the baseline bucket 2 guard assertions and comments
    When you compare the scoped assertion and comment pairs
    Then all 19 documented guards and their comments remain unchanged"""


def _plan_with_text(text):
    plan = _pair_response()
    plan.messages[-1].contents[0].text = text
    return plan


@given("a plan whose Behavior section precedes the Files list and work detail",
       target_fixture="plan")
def behavior_first():
    return _pair_response()


@given("a plan whose Behavior section follows the work detail",
       target_fixture="plan")
def behavior_last():
    plan = _pair_response()
    plan.messages[-1].contents[0].text = (
        'Files: ["crew/roles.py"]\nplan is ready' + _BEHAVIOR)
    return plan


@given("a plan with prose before the Behavior section", target_fixture="plan")
def preamble():
    return _plan_with_text(
        "Some explanation first.\n" + _BEHAVIOR.strip()
        + '\nFiles: ["crew/roles.py"]\nplan is ready')


@given("a planner escalation plan with no Behavior section", target_fixture="plan")
def escalation():
    return _plan_with_text(
        "Files: []\nQuestion: Which approach should the builder take?\n"
        "Options: A or B\nRecommendation: A")


@given("the planner skill's worked example", target_fixture="plan")
def worked_example():
    return _worked_example()


@given("the #408 Plan 1 scenarios reordered Behavior-first with no other change",
       target_fixture="plan")
def plan_408():
    return _plan_with_text(
        _BEHAVIOR_408
        + '\nFiles: ["crew/roles.py"]\nFinish the test-only tail at the named assertions.')


@when("the gate checks it", target_fixture="problem")
def check(plan):
    return _plan_read_problem(plan)


@then("it passes, with all existing checks unchanged in substance")
def passes(problem):
    assert problem is None


@then("it is rejected with the new code")
def rejected(problem):
    assert problem is not None
    assert (problem.code, problem.target) == ("plan_behavior_last", "Behavior")


@then("its Behavior section precedes its Files list and work detail")
def example_order(plan):
    assert plan.index("Behavior:") < plan.index("Files: ")
    assert plan.index("Files: ") < plan.index("Record each plan-gate rejection")


@then("the gate accepts them")
def accepts_408(plan):
    assert _plan_read_problem(plan) is None
