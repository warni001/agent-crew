"""Acceptance: the auditor judges the failing test against the
behavior and the implementation source, not the behavior alone
(#425).

The audit turn also receives the implementation source for the
plan's files, bounded to 20KB like the other audit inputs, so its
verdict can name which side is at fault from all three together —
the test's assertion, the behavior description, and the code.
Everything else about the audit turn is unchanged: it runs only on
a builder failure, it is tool-free, it always routes to the
planner, and it returns null when the evidence does not support a
verdict. A run with no readable implementation source sends
exactly the payload it sent before.

Scenarios 3 and 4 pin the wiring, not the model's judgment: the
auditor model cannot run offline, so the mocked agent returns the
canned verdict and the test asserts the payload it was given
carried all three inputs and the prescription owner came back.
"""

import asyncio
import json
from dataclasses import dataclass, field
from unittest.mock import AsyncMock, Mock

import pytest
from pytest_bdd import given, parsers, scenarios, then, when

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from crew import roles as roles_mod
from test_plan_comments import _roles_with_merger, _run
from test_routing import _approve, _plan
from test_sequential import FakeAgent, _pair_response, _tool_response

scenarios("features/auditor_implementation_code.feature")

BRANCH = "crew/task-425"
HEAD = "a" * 40

IMPL = "def add(a, b):\n    return a + b + 1\n"
TEST_ASSERTS_SIX = "from impl import add\n\n\ndef test_add():\n    assert add(2, 3) == 6\n"
TEST_ASSERTS_FIVE = "from impl import add\n\n\ndef test_add():\n    assert add(2, 3) == 5\n"
FEATURE = "Feature: Add numbers\n  Scenario: Sum\n    Given two numbers\n    When they are added\n    Then the sum is returned\n"
BEHAVIOR = "add returns the sum of its two numbers"

PLAN_WITH_CODE = (
    "Behavior:\n  Feature: Add numbers\n"
    "    Scenario: Sum\n      Given two numbers\n"
    "      When they are added\n      Then the sum is returned\n"
    'Files: ["crew/impl.py", {"create": "crew/new_impl.py"}, "tests/test_impl.py"]\n'
    "Fix add to return the sum."
)
PLAN_WITHOUT_CODE = (
    "Behavior:\n  Feature: Add numbers\n"
    "    Scenario: Sum\n      Given two numbers\n"
    "      When they are added\n      Then the sum is returned\n"
    'Files: ["tests/test_impl.py", "crew/missing.py"]\n'
    "Fix add to return the sum."
)


@dataclass
class Context:
    failures: set = field(default_factory=set)
    plan_text: str = ""
    test_source: str = ""
    feature_content: str = ""
    implementation_source: str = ""
    payload: dict = field(default_factory=dict)
    result: dict | None = None
    audit_mock: object = None
    outputs: list = field(default_factory=list)


@pytest.fixture
def context():
    return Context()


def _tmp_repo(tmp_path, test_source):
    """A minimal checkout for the evidence reader: the cwd is the
    repo root (`tools._repo_root` is `Path.cwd()`)."""
    (tmp_path / "crew").mkdir()
    (tmp_path / "crew" / "impl.py").write_text(IMPL, encoding="utf-8")
    (tmp_path / "tests" / "features").mkdir(parents=True)
    (tmp_path / "tests" / "test_impl.py").write_text(test_source, encoding="utf-8")
    (tmp_path / "tests" / "features" / "auditor.feature").write_text(FEATURE, encoding="utf-8")


def _mocked_audit(monkeypatch, tmp_path, verdict):
    """Drive the real audit turn with a mocked agent: the canned
    verdict stands in for the model, which cannot run offline."""
    monkeypatch.setattr(roles_mod, "_IMAGE_ASSETS", tmp_path / "absent-image")
    agent = Mock(run=AsyncMock(return_value=json.dumps(verdict)))
    factory = Mock(return_value=agent)
    monkeypatch.setattr(roles_mod, "Agent", factory)
    monkeypatch.setattr(roles_mod, "make_chat_client", Mock())
    return agent, factory


@given("a builder failure with a failing test")
def builder_failure_with_failing_test(context, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _tmp_repo(tmp_path, TEST_ASSERTS_SIX)
    context.failures = {"tests/test_impl.py::test_add"}
    context.plan_text = PLAN_WITH_CODE


@given("a builder failure with no readable implementation source")
def builder_failure_without_code(context, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _tmp_repo(tmp_path, TEST_ASSERTS_SIX)
    context.failures = {"tests/test_impl.py::test_add"}
    context.plan_text = PLAN_WITHOUT_CODE


@given("a builder run with no failure")
def builder_run_with_no_failure(context, monkeypatch, tmp_path):
    branch, head = BRANCH, HEAD
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan())])
    builder = FakeAgent([_tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch, 425)
    roles = _roles_with_merger(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    context.audit_mock = AsyncMock(return_value=None)
    context.outputs = _run(roles, "[prepare] Do the task", config, review,
                           audit=context.audit_mock)


@given("a failing test whose assertion contradicts the behavior but matches the code")
def assertion_matches_code(context, monkeypatch, tmp_path):
    context.test_source = TEST_ASSERTS_SIX
    context.implementation_source = IMPL
    context.result = None
    context.verdict = {
        "verdict": {"test_follows_goal": False, "behavior_concrete": True,
                    "summary": "The code returns six and the test asserts six; the behavior says five."},
        "prescription": {"change": "Fix the test to assert the sum.", "owner": "test"},
    }
    context.agent, context.factory = _mocked_audit(monkeypatch, tmp_path, context.verdict)


@given("a failing test whose assertion follows the behavior but the code does not")
def assertion_follows_behavior(context, monkeypatch, tmp_path):
    context.test_source = TEST_ASSERTS_FIVE
    context.implementation_source = IMPL
    context.result = None
    context.verdict = {
        "verdict": {"test_follows_goal": True, "behavior_concrete": True,
                    "summary": "The test asserts the sum and the code returns one more."},
        "prescription": {"change": "Fix the implementation to return the sum.", "owner": "builder"},
    }
    context.agent, context.factory = _mocked_audit(monkeypatch, tmp_path, context.verdict)


@when("the audit turn builds its input")
def audit_builds_its_input(context):
    (context.test_source, context.feature_content,
     context.implementation_source) = flow._audit_evidence_files(
        context.failures, context.plan_text)


@when("the router proceeds")
def router_proceeds(context):
    assert [name for name, _ in flow.agent_summaries(context.outputs[-1:])] == ["merger"]


@when("the audit turn runs")
def audit_turn_runs(context, clean_env):
    config = roles_mod.CrewConfig()
    context.result = asyncio.run(
        roles_mod.audit_builder_failure(
            config, task="Fix add", behavior=BEHAVIOR,
            failing_test="tests/test_impl.py::test_add",
            evidence="assert add(2, 3) == 6 failed",
            test_source=context.test_source,
            feature_content=FEATURE,
            implementation_source=context.implementation_source,
        )
    )
    context.payload = json.loads(context.agent.run.await_args.args[0])


@then("the input carries the failing test's source, the behavior, and the implementation source for the plan's files")
def input_carries_all_three(context):
    assert "assert add(2, 3) == 6" in context.test_source
    assert "Feature: Add numbers" in context.feature_content
    # The behavior travels with the same plan text, via
    # _behavior_section at the audit call site.
    assert "Feature: Add numbers" in flow._behavior_section(context.plan_text)
    assert "# crew/impl.py" in context.implementation_source
    assert "return a + b + 1" in context.implementation_source
    # The create target does not exist in the checkout yet, so it
    # contributes nothing — only readable implementation is carried.
    assert "new_impl" not in context.implementation_source


@then("no audit turn runs and no audit tax is paid")
def no_audit_turn_runs(context):
    assert context.audit_mock.await_count == 0


@then(parsers.parse('the prescription owner is "{owner}"'))
def prescription_owner_is(context, owner):
    # The auditor judged from all three inputs, not the behavior
    # alone: the payload it received carried each of them.
    assert context.payload["behavior"] == BEHAVIOR
    assert context.payload["test_source"] == context.test_source
    assert context.payload["implementation_source"] == IMPL
    assert "implementation_source" in context.factory.call_args.kwargs["instructions"]
    assert context.result is not None
    assert context.result["prescription"]["owner"] == owner


@then("the payload is exactly the payload it sent before")
def payload_is_exactly_the_old_payload(context, monkeypatch, tmp_path, clean_env):
    assert context.implementation_source == ""
    assert "assert add(2, 3) == 6" in context.test_source
    assert "Feature: Add numbers" in context.feature_content
    verdict = {
        "verdict": {"test_follows_goal": True, "behavior_concrete": True, "summary": "ok"},
        "prescription": {"change": "fix the code", "owner": "builder"},
    }
    agent, _factory = _mocked_audit(monkeypatch, tmp_path, verdict)
    config = roles_mod.CrewConfig()
    asyncio.run(
        roles_mod.audit_builder_failure(
            config, task="Fix add", behavior=BEHAVIOR,
            failing_test="tests/test_impl.py::test_add",
            evidence="assert add(2, 3) == 6 failed",
            test_source=context.test_source,
            feature_content=context.feature_content,
            implementation_source=context.implementation_source,
        )
    )
    payload = json.loads(agent.run.await_args.args[0])
    # Exactly the pre-change payload: the code field is omitted
    # when empty, like test_source and feature_content today.
    assert set(payload) == {"task", "behavior", "failing_test", "evidence",
                            "test_source", "feature_content"}
    assert payload["test_source"] == context.test_source
    assert payload["feature_content"] == context.feature_content
