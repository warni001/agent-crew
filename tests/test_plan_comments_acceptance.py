import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from pytest_bdd import given, parsers, scenarios, then, when

from conftest import prescribing_audit
from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_plan_comments import _record_comments, _run
from test_routing import _approve, _plan, _roles
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response

scenarios("features/plan_comments.feature")


@given(parsers.parse("a prepare task {case}"), target_fixture="case")
def prepare_task(case):
    return case


@when("the prepare pipeline runs", target_fixture="result")
def run_prepare(case, monkeypatch, tmp_path, caplog):
    failures = {
        "with a first plan": 0,
        "with an audit amendment": 1,
        "with a loop-diagnosis amendment": 2,
        "without an issue number": 0,
        "whose plan-comment post fails": 0,
    }[case]
    target = tools.TaskPR("crew/task-406", 42, "a" * 40)
    issue = None if case == "without an issue number" else 406
    review = flow.ReviewAttempt(target.branch, issue)
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(side_effect=[
        *(flow.BuilderPRNotReady("no open task PR") for _ in range(failures)), target,
    ]))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())

    timeline = []
    posted, comment = _record_comments(timeline)
    error = RuntimeError("injected failure from acceptance comment callback")
    if case == "whose plan-comment post fails":
        def comment(repo, issue_number, body):
            timeline.append("failed post")
            raise error

    class RecordingBuilder(FakeAgent):
        async def run(self, messages, **kwargs):
            timeline.append("builder")
            return await super().run(messages, **kwargs)

    plans = ["Do the task.", "Do it differently.", "Do it a third way."]
    planner = FakeAgent([_pair_response(_plan(text)) for text in plans[:failures + 1]])
    builder = RecordingBuilder([_tool_response("built") for _ in range(failures + 1)])
    reply = _text_response("Prepare complete.")
    reply.messages[-1].author_name = "merger"
    roles = _roles(planner, builder, reviewer=Mock(run=_approve(ledger, target)),
                   merger=FakeAgent([reply], name="merger"))
    audit = AsyncMock(side_effect=prescribing_audit(change="fix the test", owner="test"))
    diagnose = AsyncMock(return_value={"title": "break the loop"})
    with caplog.at_level(logging.WARNING, logger=flow.__name__):
        outputs = _run(roles, "[prepare] Do the task", config, review, audit=audit,
                       diagnose=diagnose, comment=comment)
    return SimpleNamespace(outputs=outputs, posted=posted, timeline=timeline, error=error,
                           audit=audit, diagnose=diagnose)


@then(parsers.parse('the final reply is authored by "{author}"'))
def final_author(result, author):
    # Summarizing a single reply cannot identify the merger by pipeline position.
    assert [name for name, _ in flow.agent_summaries(result.outputs[-1:])] == [author]


@then(parsers.parse("{posts:d} comments are posted in this order with builder runs: {timeline}"))
def comment_order(result, posts, timeline):
    assert len(result.posted) == posts
    expected = timeline.split(", ")
    assert len(result.timeline) == len(expected)
    for event, label in zip(result.timeline, expected, strict=True):
        if label in {"builder", "failed post"}:
            assert event == label
        else:
            kind, body = event
            assert kind == "comment"
            assert body.splitlines()[0].startswith(f"## {label}")


@then(parsers.parse("audit runs {audits:d} times and loop diagnosis runs {diagnoses:d} times"))
def diagnostic_counts(result, audits, diagnoses):
    assert result.audit.await_count == audits
    assert result.diagnose.await_count == diagnoses


@then("orchestration logs a warning containing the injected failure detail")
def warning_logged(result, caplog):
    assert any(record.name == flow.__name__ and record.levelno == logging.WARNING
               and str(result.error) in record.getMessage() for record in caplog.records)
