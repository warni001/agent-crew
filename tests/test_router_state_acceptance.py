"""Acceptance tests for issue #417: route by task state, not by sequence position.

HARNESS ASSUMPTION (for the implementer to reconcile — see the task report):
the router exposes one pure, offline entry point::

    from crew.router import pick_next_agent

``pick_next_agent(task_state)`` takes a plain mapping describing the task's
recorded state and returns a plain mapping describing the routing decision::

    task_state = {
        "branch": "crew/task-417",          # task branch name
        "open_pr": True | False,            # an open PR exists on the branch
        "review_verdict": None | "approve" | "request_changes",
        "outstanding_findings": [...],      # findings recorded against the PR
        "ci_state": None | "passing" | "failing" | "pending",
    }

    decision = {
        "agent": "planner" | "builder" | "reviewer" | "merger",
        "builder_invocations": int,         # builder runs caused by this decision
        "findings": [...],                  # findings attached to the handoff
        "purpose": str,                     # e.g. "coding plan"
    }

No network, no ``gh`` CLI, no chat client is touched: the state is passed in
as data, so every scenario below runs offline. If the real router's entry
point, module, or shapes differ, wire this module's single adapter
(``_route``) to it and leave the scenario assertions untouched — they assert
the spec's observable behaviour, not the adapter's internals.

Two scenarios in the feature file are meta-statements, not executable
routing behaviour; their steps below test the closest checkable reading and
the gaps are flagged in the task report:
- "No transition depends only on sequence position" is tested by reading
  the router's transition table (assumed ``crew.router.TRANSITIONS``) and
  requiring every transition to name the state it responds to.
- "Every new transition ships with an offline test" is tested by requiring
  the per-transition coverage registry in this module to list exactly one
  pinning test per transition, and that the named test exists in this module.
"""

import pytest
from pytest_bdd import given, parsers, scenario, then, when

from crew.router import TRANSITIONS, pick_next_agent


# ---------------------------------------------------------------------------
# Shared context
# ---------------------------------------------------------------------------


@pytest.fixture
def context():
    """Per-scenario scratch: the task state fed to the router, and its decision."""
    return {"task_state": {}, "decision": None}


def _route(context):
    """Single adapter between the steps and the router under test."""
    context["decision"] = pick_next_agent(context["task_state"])
    return context["decision"]


def _base_task_state(**overrides):
    state = {
        "branch": "crew/task-417",
        "open_pr": False,
        "review_verdict": None,
        "outstanding_findings": [],
        "ci_state": None,
    }
    state.update(overrides)
    return state


# ---------------------------------------------------------------------------
# Scenario: Open PR with no outstanding findings goes to the reviewer
# ---------------------------------------------------------------------------


@scenario("features/router_state.feature",
          "Open PR with no outstanding findings goes to the reviewer")
def test_open_pr_no_findings_goes_to_reviewer():
    pass


@given(parsers.parse('a task with an open PR on "{branch}" and no outstanding findings'))
def open_pr_no_findings(context, branch):
    context["task_state"] = _base_task_state(branch=branch, open_pr=True,
                                             outstanding_findings=[])


@when("the router picks the next agent")
def router_picks_next_agent(context):
    _route(context)


@then(parsers.parse('it sends the task to the "{agent}" with "{count:d}" builder invocations'))
def sends_to_agent_with_builder_invocations(context, agent, count):
    decision = context["decision"]
    assert decision["agent"] == agent
    assert decision["builder_invocations"] == count


# ---------------------------------------------------------------------------
# Scenario: No open PR goes to the planner
# ---------------------------------------------------------------------------


@scenario("features/router_state.feature", "No open PR goes to the planner")
def test_no_open_pr_goes_to_planner():
    pass


@given("a task with no open PR on its branch")
def no_open_pr(context):
    context["task_state"] = _base_task_state(open_pr=False)


@then(parsers.parse('it sends the task to the "{agent}" for a coding plan'))
def sends_to_agent_for_coding_plan(context, agent):
    decision = context["decision"]
    assert decision["agent"] == agent
    assert decision["purpose"] == "coding plan"


# ---------------------------------------------------------------------------
# Scenario: Reviewer findings go back to the planner with the findings attached
# ---------------------------------------------------------------------------


@scenario("features/router_state.feature",
          "Reviewer findings go back to the planner with the findings attached")
def test_reviewer_findings_go_to_planner():
    pass


@given("a task with reviewer findings recorded against its PR")
def reviewer_findings_recorded(context):
    findings = ["finding: plan does not cover the failing case"]
    context["task_state"] = _base_task_state(
        open_pr=True, review_verdict="request_changes",
        outstanding_findings=findings)
    context["expected_findings"] = findings


@then(parsers.parse('it sends the task to the "{agent}" with the findings attached'))
def sends_to_agent_with_findings_attached(context, agent):
    decision = context["decision"]
    assert decision["agent"] == agent
    assert decision["findings"] == context["expected_findings"]


# ---------------------------------------------------------------------------
# Scenario: No transition depends only on sequence position
# ---------------------------------------------------------------------------


@scenario("features/router_state.feature",
          "No transition depends only on sequence position")
def test_no_transition_depends_on_sequence_position():
    pass


@given("every transition in the router")
def every_transition(context):
    context["transitions"] = list(TRANSITIONS)


@when("each transition is read")
def each_transition_is_read(context):
    # Reading is the act under test: materialise each transition's stated
    # trigger so the Then step can inspect what it responds to.
    context["triggers"] = [t["state"] for t in context["transitions"]]


@then('each names the state it responds to, not a "next" step in a sequence')
def each_names_state_not_next_step(context):
    assert context["transitions"], "router must declare at least one transition"
    for transition, trigger in zip(context["transitions"], context["triggers"]):
        assert trigger, f"transition {transition!r} names no state"
        assert "next" not in str(trigger).lower(), (
            f"transition {transition!r} is defined by sequence position "
            f"({trigger!r}), not by task state"
        )


# ---------------------------------------------------------------------------
# Scenario: Every new transition ships with an offline test
# ---------------------------------------------------------------------------

# Registry: transition name -> the single test id in this module that pins it.
# The builder adds one entry per new transition; the Then step enforces the
# "1 test pins that mapping" rule instead of trusting the count by hand.
TRANSITION_TEST_COVERAGE = {
    "open-pr-no-findings-to-reviewer":
        "test_open_pr_no_findings_goes_to_reviewer",
    "no-open-pr-to-planner":
        "test_no_open_pr_goes_to_planner",
    "reviewer-findings-to-planner":
        "test_reviewer_findings_go_to_planner",
}


@scenario("features/router_state.feature",
          "Every new transition ships with an offline test")
def test_every_transition_has_offline_test():
    pass


@given("a new state-to-agent transition")
def a_new_transition(context):
    # The suite's transitions are the router's declared ones; a transition
    # with no entry in the coverage registry is an unpinned transition.
    context["transitions"] = list(TRANSITIONS)


@when("the offline suite runs")
def offline_suite_runs(context):
    context["coverage"] = TRANSITION_TEST_COVERAGE


@then(parsers.parse('"{count:d}" test pins that mapping, and the suite passes'))
def one_test_pins_mapping_and_suite_passes(context, count):
    for transition in context["transitions"]:
        name = transition["name"]
        pinned = [t for t in context["coverage"] if t == name]
        assert len(pinned) == count, (
            f"transition {name!r} has {len(pinned)} pinning tests, "
            f"expected {count}"
        )
        # The registry value must name a real test in this module, not
        # just a string: a typo'd or deleted test name used to pass
        # silently because only the key was checked.
        test_name = context["coverage"][name]
        assert callable(globals().get(test_name)), (
            f"transition {name!r} is pinned to {test_name!r}, "
            f"which is not a test in this module"
        )
    # The suite passing is established by this module itself running green
    # under pytest; a failure anywhere in it fails this step's run.


def test_coverage_entry_naming_no_test_fails_the_step():
    """A registry entry pointing at a nonexistent test fails the step.

    Regression for the Copilot omnibus review of 31038e4 — the step
    used to check only that the transition name was a registry key,
    so a typo'd or deleted test name passed silently.
    """
    context = {
        "transitions": [{"name": "open-pr-no-findings-to-reviewer"}],
        "coverage": {"open-pr-no-findings-to-reviewer": "test_no_such_test"},
    }
    with pytest.raises(AssertionError, match="not a test in this module"):
        one_test_pins_mapping_and_suite_passes(context, 1)


def test_pick_next_agent_walks_the_table(monkeypatch):
    """The table drives routing: replacing it changes the decision.

    Regression for the Copilot review of #426 — pick_next_agent used
    to hard-code the three branches and never read TRANSITIONS, so
    the table could drift from the routing without any test failing.
    """
    import crew.router as router_mod

    marker = {
        "name": "marker",
        "state": "any state",
        "decide": lambda state: {
            "agent": "merger",
            "builder_invocations": 0,
            "findings": [],
            "purpose": "marker",
        },
    }
    monkeypatch.setattr(router_mod, "TRANSITIONS", [marker])
    assert router_mod.pick_next_agent({})["agent"] == "merger"
