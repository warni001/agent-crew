import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from agent_framework import AgentResponse
from pytest_bdd import given, parsers, scenarios, then, when

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import TableLedger, use_review_ledger
from test_sequential import FakeAgent, _pair_response, _text_response
from test_table_ledger import URL, FakeTable, _tool_exchange

scenarios("features/builder_shell_audit.feature")

ISSUE = 371
BRANCH = "crew/task-371"
ALLOWED = "pwd"
REFUSED = "echo hello"


@pytest.fixture
def table():
    return FakeTable()


@pytest.fixture
def ledger(table):
    return TableLedger(URL, client=table)


@pytest.fixture
def run_builder(tmp_path, monkeypatch, ledger):
    target = tools.TaskPR(BRANCH, 42, "a" * 40)
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    config = CrewConfig(deadline_iso="2099-01-01T00:00:00Z")
    shell = tools.build_builder_shell(workdir=str(tmp_path)).as_function().func

    def run(*commands):
        merger_reply = _text_response("left open")
        merger_reply.messages[-1].author_name = "merger"

        async def build(messages, *, session):
            transcript = []
            for i, command in enumerate(commands):
                reply = await shell(command)
                transcript.extend(_tool_exchange(str(i), "run_shell", {"command": command}, reply))
            return AgentResponse(messages=transcript)

        roles = {
            "planner": FakeAgent([_pair_response()]),
            "builder": Mock(run=build),
            "reviewer": FakeAgent([_text_response("review complete")]),
            "merger": FakeAgent([merger_reply]),
        }
        review = flow.ReviewAttempt(BRANCH, issue_number=ISSUE)
        with use_review_ledger(ledger):
            return asyncio.run(flow.run_task(roles, "[prepare] Update docs", config, review=review))

    return run


@given("the builder has an allowed shell command for issue 371", target_fixture="command")
def allowed_command():
    return ALLOWED


@given("the builder has a shell command the policy refuses for issue 371", target_fixture="command")
def refused_command():
    return REFUSED


@when("the command executes and the controller handles its reply")
def execute_command(run_builder, command):
    # The run ends with the task left open: the pipeline ran through
    # to the merger, whose response is the run's last output.
    assert [name for name, _ in flow.agent_summaries(run_builder(command))][-1] == "merger"


@when("the controller handles the policy refusal", target_fixture="stall")
def handle_refusal(run_builder, command):
    with pytest.raises(flow.TaskStalled) as exc:
        run_builder(command)
    return exc.value


def assert_record(row, command, decision):
    assert row["event"] == "shell_command"
    assert row["command"] == command
    assert row["decision"] == decision
    assert row["issue_number"] == ISSUE
    assert datetime.fromisoformat(row["ts"]).utcoffset() == timedelta(0)


@then('the ledger records the command with decision "allow", issue 371, and a UTC timestamp',
      target_fixture="allowed_record")
def check_allowed_record(ledger, command):
    row, = ledger.shell_commands(ISSUE)
    assert_record(row, command, "allow")
    return row


@then("the record does not contain stdout, stderr, or a denial reason")
def check_no_output(allowed_record):
    # Exactly these fields: an extra field (stdout, stderr, a denial
    # reason) would leak builder output into the ledger.
    assert allowed_record.keys() == {"event", "command", "decision", "issue_number", "ts"}


@then('the ledger records the command with decision "deny", issue 371, a UTC timestamp, and the policy reason')
def check_refusal_record(ledger, command):
    row, = ledger.shell_commands(ISSUE)
    assert_record(row, command, "deny")
    assert row["reason"] == "command does not match allowlist"


@then(parsers.parse('the task stalls as "{reason}" with "{outcome}" and the denied command'))
def check_stall(stall, command, reason, outcome):
    assert stall.reason == reason
    assert f"outcome: {outcome}" in str(stall)
    assert f"denied command: {command}" in str(stall)


@given("a builder run for issue 371 produced 1 allowed and 1 denied shell decision")
def run_both_commands(ledger, run_builder):
    ledger.start_writer()
    try:
        with pytest.raises(flow.TaskStalled, match="outcome: tool_blocked"):
            run_builder(ALLOWED, REFUSED)
    finally:
        ledger.close()


@when("a fresh ledger queries the same store after the writer closes", target_fixture="records")
def reopen_ledger(table):
    reopened = TableLedger(URL, client=table)
    return reopened.shell_commands(ISSUE), reopened.shell_commands(372)


@then("issue 371 returns both shell records")
def check_persisted_records(records):
    allowed, refused = records[0]
    assert_record(allowed, ALLOWED, "allow")
    assert_record(refused, REFUSED, "deny")


@then("issue 372 returns no shell records")
def check_issue_isolation(records):
    assert records[1] == []


@given('issue 371 has 3 allowed invocations and 1 refusal for "pip index versions"')
def seed_counts(ledger):
    for command in ("pip index versions alpha", "python -m pip index versions beta",
                    "python3 -m pip index versions gamma"):
        ledger.record("shell_command", issue_number=ISSUE, command=command, decision="allow")
    ledger.record("shell_command", issue_number=ISSUE, command="pip index versions delta",
                  decision="deny", reason="test refusal")
    ledger.record("shell_command", issue_number=372, command="pip index versions alpha", decision="allow")


@when("the ledger counts shell usage for issue 371", target_fixture="counts")
def count_subcommands(ledger):
    return ledger.shell_command_counts(ISSUE), ledger.shell_command_counts(ISSUE, decision="deny")


@then(parsers.parse('the default count for "{command}" is {count:d}'))
def check_allowed_count(counts, command, count):
    assert counts[0][command] == count


@then(parsers.parse('the count for decision "deny" is {count:d}'))
def check_denied_count(counts, count):
    assert counts[1]["pip index versions"] == count
