import asyncio
from dataclasses import dataclass, field
from unittest.mock import AsyncMock, Mock

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from conftest import null_audit, prescribing_audit
from crew import orchestration as flow, tools
from crew.codes import FailureSignature
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_routing import _denied_response, _plan
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response

scenarios("features/router_transitions.feature", "features/failure_signatures.feature")


@given("the plan gate twice emits the same unregistered code and target")
def unknown_code(script, monkeypatch):
    unclassified(script, monkeypatch, code="plan_unregistered")


@given("two rejections record the same finding ID with different notes")
def rephrased(script):
    script.verdicts = [("changes_requested", notes, "build") for notes in
                       ("Add the missing assertion", "The assertion still needs to be added")]
    script.finding_ids = ["missing-assertion"] * 2


@given(parsers.parse("two rejections share an opening line with {identity}"))
def shared_opening(script, identity):
    script.verdicts = [("changes_requested", f"Blocking finding\n{detail}", "build")
                       for detail in ("Missing assertion", "Wrong return value")]
    script.finding_ids = ["missing-assertion", "wrong-result"] if identity == "different IDs" else []


@then("the loop evidence includes both versions of the notes")
def both_notes(script):
    assert "First occurrence:\nAdd the missing assertion" in str(script.error)
    assert "The assertion still needs to be added" in str(script.error)
    assert all(part in script.reviewer_inputs[1] for part in
               ("missing-assertion", "Add the missing assertion"))


@then("the latest rejection remains available for normal settlement")
def normal_settlement(script, review):
    assert script.error is None
    assert review.target == REPAIRED
    assert review.transitions == [*SUCCESS[:2], ("reviewer", "builder", "changes_requested: repair")]
    assert str(review.outputs[-1]) == f"changes_requested at {REPAIRED.head}"


def _pr_with_failed_check(url):
    return {"mergeable": "MERGEABLE", "statusCheckRollup": [
        {"name": "test", "status": "COMPLETED", "conclusion": "FAILURE", "detailsUrl": url},
    ]}


@given('the check named "test" fails on two runs with different URLs')
def ci_reruns(script):
    script.prs = [_pr_with_failed_check(url) for url in
                  ("https://ci.example/run/1", "https://ci.example/run/2")]


@when("the PR gate reports the blockers")
def report_blockers(script):
    script.blockers = [tools._pr_check_state(pr)[0] for pr in script.prs]


@then('both signatures match on PR check "test" with code "pr_ci_failed"')
def ci_identity(script):
    assert all(len(run) == 1 for run in script.blockers)
    first, second = (run[0].signature for run in script.blockers)
    assert first == FailureSignature("pr", "test", "pr_ci_failed")
    assert first.matches(second)

BRANCH = "crew/task-331"
HEAD = tools.TaskPR(BRANCH, 42, "a" * 40)
REPAIRED = tools.TaskPR(BRANCH, 42, "b" * 40)
FINDING = "Fix the missing assertion"
SUCCESS = [("planner", "builder", "plan verified"),
           ("builder", "reviewer", "PR verified"),
           ("reviewer", "merger", "approved")]


def text(messages):
    return "\n".join(message.text or "" for message in messages)


@dataclass
class Script:
    plans: list = field(default_factory=lambda: [_pair_response("original plan")])
    builds: list = field(default_factory=lambda: ["delivered"])
    # (verdict, notes, fault_target): fault_target is None for an
    # approved sign-off and for a build fault with no target set.
    verdicts: list = field(default_factory=lambda: [("approved", "", None)])
    audit: object = null_audit
    error: flow.TaskStalled | None = None
    finding_ids: list = field(default_factory=list)
    prs: list = field(default_factory=list)
    blockers: list = field(default_factory=list)
    reviewer_inputs: list = field(default_factory=list)
    planner_inputs: list = field(default_factory=list)
    builder_inputs: list = field(default_factory=list)


@pytest.fixture
def script():
    return Script()


@given("the planner supplies a verified plan and the builder delivers a verified PR")
def verified(script):
    script.plans = [_pair_response("verified plan")]
    script.builds = ["delivered"]


@given(parsers.parse('the planner first submits a plan with "{defect}"'))
def unverified(script, defect):
    if defect == "missing scenarios":
        first = _pair_response()
        first.messages[-1].contents[0].text = 'Files: ["crew/roles.py"]'
    elif defect == "failed read result":
        first = _pair_response(path="README.md", result="Error: Function failed.")
    elif defect == "read exception":
        first = _pair_response(path="missing.py", result=None, exception=FileNotFoundError("missing file"))
    else:
        assert defect == "wrong file read"
        first = _pair_response(path="README.md")
    script.plans = [first, _pair_response("amended plan")]


@given(parsers.parse('the builder first reports "{failure}" and then delivers a verified PR'))
def audited(script, failure):
    script.builds = [failure, "delivered"]
    script.plans.append(_pair_response("amended plan: verify the delivery evidence"))
    script.audit = prescribing_audit(change="verify the delivery evidence", owner="planner")


@given("a missing PR and no audit available")
def no_audit(script):
    script.builds = ["no PR"]
    script.audit = None


@given(parsers.parse('the builder outcomes are "{outcomes}"'))
def build_outcomes(script, outcomes):
    script.builds = outcomes.split(", ")
    script.plans.extend(_pair_response(f"amended plan {i}") for i in range(2, len(script.builds) + 1))
    # Each failure is audited and the audit prescribes, so the
    # router re-plans between outcomes (issue #451: a null audit
    # stalls as insufficient evidence instead of re-planning).
    script.audit = prescribing_audit()


@given("the plan gate returns two unclassified failures and then accepts the plan")
def unclassified(script, monkeypatch, code="unclassified"):
    script.plans.extend([_pair_response("second plan"), _pair_response("third plan")])
    check = flow._plan_read_problem
    problems = iter(["Unknown problem A", "Unknown problem B"])

    def plan_gate(response, **kwargs):
        if issue := next(problems, None):
            return flow.PlanProblem(issue, code=code, target="Files")
        return check(response, **kwargs)

    monkeypatch.setattr(flow, "_plan_read_problem", plan_gate)


@given("the plan gate rejects two plans for a missing Feature line")
def missing_feature_twice(script, monkeypatch):
    script.plans.extend([_pair_response("second plan"), _pair_response("third plan")])
    check = flow._plan_read_problem
    calls = {"count": 0}

    def plan_gate(response, **kwargs):
        calls["count"] += 1
        if calls["count"] <= 2:
            return flow.PlanProblem(
                "Behavior: missing Feature line — the Behavior section must start with a Feature: line.",
                code="plan_incomplete", target="Behavior",
            )
        return check(response, **kwargs)

    monkeypatch.setattr(flow, "_plan_read_problem", plan_gate)


@given("the reviewer requests changes and approves the repaired head")
def changes(script):
    script.verdicts.insert(0, ("changes_requested", FINDING, "build"))


@given("the reviewer repeats the finding on the repaired head")
def repeated_review(script):
    script.verdicts = [("changes_requested", FINDING, "build")] * 2
    script.finding_ids = ["missing-assertion"] * 2


@given("the reviewer finds fault with the plan rather than the build")
def plan_fault(script):
    script.verdicts.insert(0, ("changes_requested", "Plan fault: wrong files", "plan"))
    script.plans.append(_pair_response("amended plan"))
    script.builds.append("delivered")


@given("the planner asks a question with options and a recommendation")
def question(script):
    script.plans = [_pair_response(_plan(question="Which approach?"))]


@given("a verified plan followed by a stale shell declaration")
def stale_declaration(script):
    script.plans[0].messages[-1].contents[0].text += '\nGrants: ["env"]'


@when("the router processes the task", target_fixture="review")
def process(script, monkeypatch, tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(BRANCH)
    targets = iter([HEAD, REPAIRED])
    outcome = None

    class Planner(FakeAgent):
        async def run(self, messages, *, session):
            script.planner_inputs.append(text(messages))
            response = await super().run(messages, session=session)
            response.messages[-1].author_name = "planner"
            return response

    class Builder(FakeAgent):
        async def run(self, messages, *, session):
            nonlocal outcome
            if messages[0].text and messages[0].text.startswith("Repair PR"):
                outcome = "repaired"
                response = _tool_response("repaired PR #42")
            else:
                script.builder_inputs.append(text(messages))
                outcome = self.replies.pop(0)
                if outcome == "no action":
                    response = _text_response("no action")
                elif outcome == "blocked tool":
                    response = _denied_response("run_shell", '{"command": "env"}',
                                                "Command rejected by policy: matches denylist")
                else:
                    response = _tool_response(outcome)
            response.messages[-1].author_name = "builder"
            return response

    class Merger(FakeAgent):
        async def run(self, messages, *, session):
            response = await super().run(messages, session=session)
            response.messages[-1].author_name = "merger"
            return response

    def verify(repo, branch):
        if outcome == "no PR":
            raise flow.BuilderPRNotReady("no open task PR")
        if outcome == "no commit":
            raise flow.BuilderPRNotReady("No task commit", "pr_no_changes")
        if outcome == "verification":
            raise RuntimeError("pushed head does not match")
        assert outcome in ("delivered", "repaired")
        return next(targets)

    verdicts = iter(script.verdicts)

    async def review_pr(messages, *, session):
        verdict, notes, fault_target = next(verdicts)
        target = review.target
        assert f"at head {target.head}" in text(messages)
        index = len(script.reviewer_inputs)
        script.reviewer_inputs.append(text(messages))
        fields = {"finding_id": script.finding_ids[index]} if index < len(script.finding_ids) else {}
        ledger.record("review_sign_off", pr_number=target.number, head_sha=target.head,
                      verdict=verdict, notes=notes, fault_target=fault_target, **fields)
        response = _text_response(f"{verdict} at {target.head}")
        response.messages[-1].author_name = "reviewer"
        return response

    monkeypatch.setattr(flow, "_verify_builder_pr", verify)
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    roles = dict(planner=Planner(script.plans), builder=Builder(script.builds),
                 reviewer=Mock(run=review_pr), merger=Merger([_text_response("left open")], "merger"))
    try:
        asyncio.run(flow.run_task(roles, "[prepare] Update docs", config, review=review, audit=script.audit))
    except flow.TaskStalled as exc:
        script.error = exc
    return review


@then("the trace shows plan verification, PR verification, and approval in order")
def success(review, script):
    assert script.error is None
    assert review.transitions == SUCCESS
    # The run ends with the task left open: the pipeline ran through
    # to the merger, whose response is the run's last output.
    assert [name for name, _ in flow.agent_summaries(review.outputs)][-1] == "merger"


@then(parsers.parse('the planner receives "{diagnostic}" before an amended plan reaches the builder'))
def plan_rejected(review, script, diagnostic):
    assert "Plan gate rejected the plan" in script.planner_inputs[1]
    assert diagnostic in script.planner_inputs[1]
    assert "amended plan" in script.builder_inputs[0]
    assert review.transitions[0][:2] == ("planner", "planner")
    assert review.transitions[1:] == SUCCESS


@then(parsers.parse('the planner receives "{evidence}" and the audit prescription before the builder receives the amended plan'))
def audit_handoff(review, script, evidence):
    revised_input = script.planner_inputs[1]
    assert evidence in revised_input
    assert "Audit verdict: the test asserts a mock side effect" in revised_input
    assert "Prescription (planner): verify the delivery evidence" in revised_input
    assert "amended plan: verify the delivery evidence" in script.builder_inputs[1]
    assert "original plan" not in script.builder_inputs[1]
    assert "Audit verdict:" not in script.builder_inputs[1]
    assert review.transitions[1][:2] == ("builder", "planner")
    assert evidence in review.transitions[1][2]
    assert review.transitions[-2:] == SUCCESS[-2:]
    # The run ends with the task left open: the pipeline ran through
    # to the merger, whose response is the run's last output.
    assert [name for name, _ in flow.agent_summaries(review.outputs)][-1] == "merger"
    assert [role for role, _ in flow.agent_summaries(review.outputs)][:5] == [
        "planner", "builder", "planner", "builder", "reviewer",
    ]


@then(parsers.parse('the run stalls as "{reason}" with "{detail}"'))
def stalled(script, reason, detail):
    assert script.error is not None
    assert script.error.reason == reason
    assert detail in str(script.error)


@then("the trace contains no retry")
def no_retry(review):
    assert review.transitions == SUCCESS[:1]
    assert [name for name, _ in flow.agent_summaries(review.outputs)] == ["planner", "builder"]


@then(parsers.parse('the run ends with "{result}" after {attempts:d} builder attempts'))
def attempt_bound(review, script, result, attempts):
    assert sum(name == "builder" for name, _ in flow.agent_summaries(review.outputs)) == attempts
    if result == "left open":
        assert script.error is None
        # The run ends with the task left open: the pipeline ran through
        # to the merger, whose response is the run's last output.
        assert [name for name, _ in flow.agent_summaries(review.outputs)][-1] == "merger"
        assert "no open task PR" in review.transitions[1][2]
        assert "No task commit" in review.transitions[3][2]
        assert review.transitions[-3:] == SUCCESS
    else:
        assert script.error is not None and script.error.reason == result
        evidence = str(script.error)
        if result == "task_loop_detected":
            assert "Pattern:" in evidence and "no_pr" in evidence
            assert "builder -> planner" in evidence
            assert evidence.count("no open task PR") >= 2
        else:
            assert "after 3 attempt(s) (outcome: tool_blocked)" in evidence
            assert "denied command: env" in evidence


@then("both rejections appear in the trace before the PR is reviewed")
def unclassified_trace(review):
    assert review.transitions[:2] == [
        ("planner", "planner", "plan_unverified: Unknown problem A"),
        ("planner", "planner", "plan_unverified: Unknown problem B"),
    ]
    assert review.transitions[2:] == SUCCESS


@then("the trace shows repair followed by approval of the new head")
def repair(review):
    assert review.target == REPAIRED
    assert review.transitions == [*SUCCESS[:2], ("reviewer", "builder", "changes_requested: repair"), SUCCESS[-1]]
    assert [output for role, output in flow.agent_summaries(review.outputs) if role == "reviewer"] == [
        f"changes_requested at {HEAD.head}", f"approved at {REPAIRED.head}",
    ]
    # The run ends with the task left open: the pipeline ran through
    # to the merger, whose response is the run's last output.
    assert [name for name, _ in flow.agent_summaries(review.outputs)][-1] == "merger"


@then("the evidence includes the reviewer to builder transition and both findings")
def reviewer_loop(script, review):
    evidence = str(script.error)
    assert "reviewer -> builder" in evidence
    assert f"First occurrence:\n{FINDING}" in evidence
    assert f"Second occurrence:\nReviewer raised the same finding again on re-review:\n{FINDING}" in evidence
    assert review.transitions[-1] == ("reviewer", "builder", "changes_requested: repair")


@then("the planner receives the review finding and the amended plan goes to the builder")
def reviewer_replan(script, review):
    assert "Plan fault: wrong files" in script.planner_inputs[1]
    assert "amended plan" in script.builder_inputs[1]
    assert review.transitions == [*SUCCESS[:2],
                                  ("reviewer", "planner", "reviewer_plan_fault: Plan fault: wrong files"),
                                  *SUCCESS]


@then("the stall contains the options and recommendation before any build")
def question_evidence(script, review):
    assert "Options: do it; skip it" in str(script.error)
    assert "Recommendation: do it, because it is the task" in str(script.error)
    no_build(review)


def no_build(review):
    assert review.transitions == []
    assert [role for role, _ in flow.agent_summaries(review.outputs)] == ["planner"]
