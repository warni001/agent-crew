"""Acceptance: the router routes on the sign-off's fault_target field.

Drives run_task end to end with FakeAgents, the same harness shape as
test_router_transitions_acceptance, but with the reviewer verdicts
carrying an explicit fault_target. The invalid-target scenario calls
record_sign_off directly: validation precedes any token or gh use, so
no mocking is needed for it.
"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from conftest import null_audit
from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response

scenarios("features/structured_reviewer_verdict.feature")

BRANCH = "crew/task-418"
HEAD = tools.TaskPR(BRANCH, 42, "a" * 40)
REPAIRED = tools.TaskPR(BRANCH, 42, "b" * 40)


def text(messages):
    return "\n".join(message.text or "" for message in messages)


@pytest.fixture
def script():
    # (verdict, notes, fault_target) per reviewer turn, in order.
    return {"verdicts": [("approved", "", None)],
            "plans": [_pair_response("verified plan")],
            "builds": ["delivered"],
            "error": None}


@given(parsers.parse('a changes_requested sign-off with fault_target "{target}"'))
def sign_off_with_target(script, target):
    script["verdicts"] = [("changes_requested", "Plan fault: wrong files", target),
                          ("approved", "", None)]
    script["plans"].append(_pair_response("amended plan"))
    script["builds"].append("delivered")


@given("an approved sign-off with no fault_target")
def approved_sign_off(script):
    script["verdicts"] = [("approved", "", None)]


@given(parsers.parse('a sign-off with fault_target "{target}"'))
def invalid_target(script, target):
    script["fault_target"] = target


@when("the router reads the sign-off", target_fixture="review")
def process(script, monkeypatch, tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(BRANCH)
    targets = iter([HEAD, REPAIRED])
    outcome = {"value": None}

    class Planner(FakeAgent):
        async def run(self, messages, *, session):
            response = await super().run(messages, session=session)
            response.messages[-1].author_name = "planner"
            return response

    class Builder(FakeAgent):
        async def run(self, messages, *, session):
            if messages[0].text and messages[0].text.startswith("Repair PR"):
                response = _tool_response("repaired PR #42")
            else:
                outcome["value"] = self.replies.pop(0)
                response = _tool_response(outcome["value"])
            response.messages[-1].author_name = "builder"
            return response

    class Merger(FakeAgent):
        async def run(self, messages, *, session):
            response = await super().run(messages, session=session)
            response.messages[-1].author_name = "merger"
            return response

    def verify(repo, branch):
        if outcome["value"] not in ("delivered", "repaired"):
            raise flow.BuilderPRNotReady("no open task PR")
        return next(targets)

    verdicts = iter(script["verdicts"])

    async def review_pr(messages, *, session):
        verdict, notes, fault_target = next(verdicts)
        target = review.target
        assert f"at head {target.head}" in text(messages)
        ledger.record("review_sign_off", pr_number=target.number, head_sha=target.head,
                      verdict=verdict, notes=notes, fault_target=fault_target)
        response = _text_response(f"{verdict} at {target.head}")
        response.messages[-1].author_name = "reviewer"
        return response

    monkeypatch.setattr(flow, "_verify_builder_pr", verify)
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    roles = dict(planner=Planner(script["plans"]), builder=Builder(script["builds"]),
                 reviewer=Mock(run=review_pr), merger=Merger([_text_response("left open")], "merger"))
    try:
        asyncio.run(flow.run_task(roles, "[prepare] Update docs", config, review=review, audit=null_audit))
    except flow.TaskStalled as exc:
        script["error"] = exc
    return review


@when("record_sign_off is called", target_fixture="rejection")
def call_sign_off(script):
    with pytest.raises(ValueError) as exc:
        tools.record_sign_off(42, "changes_requested", "a" * 40, "notes",
                              fault_target=script["fault_target"])
    return exc.value


@then(parsers.parse('it routes the task to the "{role}" for a re-plan'))
def routes_to_planner(review, role):
    assert ("reviewer", "planner", "reviewer_plan_fault: Plan fault: wrong files") in review.transitions


@then(parsers.parse('it routes the task to the "{role}" for repair, even if the notes quote "Plan fault:"'))
def routes_to_builder(review, role):
    assert ("reviewer", "builder", "changes_requested: repair") in review.transitions


@then(parsers.parse('it routes the task to the "{role}"'))
def routes_to_merger(review, role):
    assert review.transitions[-1][:2] == ("reviewer", "merger")
    assert review.transitions[-1][2] == "approved"


@then(parsers.parse('it raises a "{error}"'))
def raises(rejection, error):
    assert error in type(rejection).__name__
