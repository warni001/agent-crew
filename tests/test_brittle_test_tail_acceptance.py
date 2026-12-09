"""Exercise the revised assertions and preserve the explicitly scoped guards."""

import ast
import inspect
import linecache
from pathlib import Path
from textwrap import dedent
from unittest.mock import Mock

from pytest_bdd import given, scenario, then, when

import test_main_loop as loop
import test_ship as ship
import test_table_ledger as table
import test_verify_only as verify
from crew.ledger import Ledger
from test_main_loop import config_mod, feedback_mod, ledger_mod, main_mod, no_real_branch_setup

FEATURE = "features/brittle_test_tail.feature"


@scenario(FEATURE, "Settlement asserts are exclusive")
def test_terminal_exclusivity():
    pass


@given("the 3 existing settlement tests pass with normal ledger readbacks", target_fixture="settlement_cases")
def normal_settlement(tmp_path, monkeypatch, main_mod, config_mod, ledger_mod, no_real_branch_setup):
    common = dict(main_mod=main_mod, config_mod=config_mod, ledger_mod=ledger_mod)
    cases = [
        (loop.test_done_or_failed_run_closes_only_source_issue, dict(common, issue_number=42, failed=failed))
        for failed in (False, True)
    ] + [
        (loop.test_unverified_verdict_cannot_finish_or_requeue,
         dict(common, no_real_branch_setup=no_real_branch_setup, verdict=verdict, mismatch="issue"))
        for verdict in ("approved", "changes_requested")
    ] + [(ship.test_prepare_repair_checks_new_head_or_reports_stall, {"end": "red"})]
    for index, (test, kwargs) in enumerate(cases):
        path = tmp_path / f"normal-{index}"
        path.mkdir()
        with monkeypatch.context() as patch:
            test(**kwargs, tmp_path=path, monkeypatch=patch)
    return cases


@when("the readbacks include both task_finished and task_stalled", target_fixture="poisoned_results")
def poisoned_settlement(settlement_cases, tmp_path, monkeypatch):
    entries = Ledger.entries
    results = []
    for index, (test, kwargs) in enumerate(settlement_cases):
        path = tmp_path / f"poisoned-{index}"
        path.mkdir()
        injected = False

        def poisoned(ledger):
            nonlocal injected
            rows = entries(ledger)
            if (inspect.currentframe().f_back.f_code is test.__code__
                    and ledger.path == path / "ledger.jsonl"):
                injected = True
                return rows + [{"event": "task_finished"}, {"event": "task_stalled"}]
            return rows

        with monkeypatch.context() as patch:
            patch.setattr(Ledger, "entries", poisoned)
            try:
                test(**kwargs, tmp_path=path, monkeypatch=patch)
            except Exception as error:
                results.append((test, injected, error))
            else:
                results.append((test, injected, None))
    return results


@then("all 3 tests fail at their terminal exclusivity assertions")
def check_exclusivity(poisoned_results):
    failures = []
    for test, injected, error in poisoned_results:
        if not injected or not isinstance(error, AssertionError):
            failures.append((test.__name__, injected, repr(error)))
            continue
        frame = error.__traceback__
        while frame.tb_next is not None:
            frame = frame.tb_next
        line = linecache.getline(test.__code__.co_filename, frame.tb_lineno).strip()
        if frame.tb_frame.f_code is not test.__code__ or not line.startswith("assert terminal == ["):
            failures.append((test.__name__, "unexpected failure site", line))
    assert not failures, failures


@scenario(FEATURE, "Verify-only string takes the #399 pattern")
def test_merger_attribution():
    pass


@given("verification findings send the flow back to the planner and the flow reaches the merger", target_fixture="verify_flow")
def verify_flow():
    return verify.test_verify_only_findings_route_back_to_planner


@when("the fake merger returns different text", target_fixture="merger_run")
def alternate_merger_reply(verify_flow, monkeypatch, tmp_path):
    fake_agent = verify.FakeAgent
    seen = []

    class AlternateMerger(fake_agent):
        async def run(self, messages, **kwargs):
            reply = await super().run(messages, **kwargs)
            if self.name == "merger":
                reply.messages[-1].contents[0].text = "A different prepare-mode report."
                seen.append(reply)
            return reply

    monkeypatch.setattr(verify, "FakeAgent", AlternateMerger)
    summaries = Mock(wraps=verify.flow.agent_summaries)
    monkeypatch.setattr(verify.flow, "agent_summaries", summaries)
    verify_flow(monkeypatch, tmp_path)
    return seen, summaries


@then('the final summary identifies "merger" without pinning the reply text')
def check_merger(merger_run):
    seen, summaries = merger_run
    reply, = seen
    assert reply.messages[-1].author_name == "merger"
    assert summaries.call_args.args[0][-1] is reply
    assert str(reply) == "A different prepare-mode report."


@scenario(FEATURE, "Partition list takes the subset pattern")
def test_partition_trace():
    pass


@given("the shell audit queries both issue partitions", target_fixture="partition_test")
def partition_test():
    return table.test_builder_shell_audit_survives_table_reopen


@when("the query trace records each queried partition only once", target_fixture="partition_trace")
def coalesced_trace(partition_test, tmp_path, monkeypatch):
    fake_table = table.FakeTable
    clients = []

    class CoalescingTable(fake_table):
        def __init__(self):
            super().__init__()
            clients.append(self)

        def query_entities(self, *args, **kwargs):
            yield from super().query_entities(*args, **kwargs)
            self.partitions[:] = dict.fromkeys(self.partitions)

    monkeypatch.setattr(table, "FakeTable", CoalescingTable)
    partition_test(tmp_path, monkeypatch)
    client, = clients
    return client.partitions


@then('the existing test still passes with "shell-371" and "shell-372" in the trace')
def check_coalesced_trace(partition_trace):
    assert {"shell-371", "shell-372"} <= set(partition_trace)
    assert len(partition_trace) == len(set(partition_trace))


@scenario(FEATURE, "Verify-only call counts carry their guard")
def test_verify_guards():
    pass


@scenario(FEATURE, "Untouched baseline sites resolved")
def test_baseline_sites():
    pass


@scenario(FEATURE, "Missed inventory sites resolved")
def test_missed_sites():
    pass


@scenario(FEATURE, "Deliberate keeps untouched")
def test_deliberate_keeps():
    pass


@given("the verification-findings and invalid-declaration paths", target_fixture="sources")
@given("the scoped heartbeat, handoff, lesson, shipping, and sandbox assertions", target_fixture="sources")
@given("the scoped shipping and plan-comment assertions", target_fixture="sources")
@given("the baseline bucket 2 guard assertions and comments", target_fixture="sources")
def sources():
    return Path(__file__).parent


@when("you inspect the scoped planner and builder call counts", target_fixture="scoped")
@when("you review each site in its enclosing test", target_fixture="scoped")
@when("you inspect the retained exact checks", target_fixture="scoped")
@when("you compare the scoped assertion and comment pairs", target_fixture="scoped")
def scoped_source(sources):
    def check(module, function, excerpt):
        text = (sources / f"test_{module}.py").read_text(encoding="utf-8")
        node = next(node for node in ast.parse(text).body
                    if isinstance(node, ast.FunctionDef) and node.name == function)
        lines = text.splitlines()[node.lineno - 1:node.end_lineno]
        expected = dedent(excerpt).strip()
        size = len(expected.splitlines())
        assert any(dedent("\n".join(lines[i:i + size])) == expected
                   for i in range(len(lines) - size + 1)), (module, function, expected)
    return check


@then("all 3 count assertions explain the extra work they reject")
def check_verify_guards(scoped):
    findings = "test_verify_only_findings_route_back_to_planner"
    scoped("verify_only", findings, '''
        # Reject any replan beyond the one prompted by the findings.
        assert len(roles["planner"].calls) == 2
    ''')
    scoped("verify_only", findings, '''
        # Reject a duplicate build after the findings-driven replan.
        assert len(roles["builder"].calls) == 1
    ''')
    scoped("verify_only", "test_verify_only_bad_declaration_replans", '''
        # The one replan escalates; another planner turn would be extra work.
        assert len(roles["planner"].calls) == 2
    ''')


@then('each site checks behavior or documents its exact guard, including "1 distinct audited head"')
def check_baseline_sites(scoped):
    scoped("main_loop", "test_heartbeat_requires_verified_change_and_stays_released", '''
        # One audit write per exercised poll: reject missing or duplicate writes.
        assert sum(row["event"] == "heartbeat_poll" for row in ledger.entries()) == 5
    ''')
    scoped("main_loop", "test_run_one_task_sets_up_the_task_branch", '''
        # A duplicate workflow invocation would execute the task twice.
        assert len(seen) == 1
        prompt = seen[0]
        assert prompt.splitlines()[0] == "do the thing"
        assert "Work on branch: crew/task-7" in prompt
        assert "checked out for this task" in prompt
        assert "do not create another branch" in prompt
    ''')
    scoped("ship", "test_empty_plan_cannot_select_existing_pr", '''
        # Reject any further replan after replacing the empty plan.
        assert len(roles["planner"].calls) == 2
        # Reject a duplicate build on the replacement plan.
        assert len(roles["builder"].calls) == 1
    ''')
    scoped("ship", "test_prepare_repair_checks_new_head_or_reports_stall", '''
        # Reject a second repair; the single repair reuses the build session.
        assert len(builder.calls) == 2 and builder.sessions[0] is builder.sessions[1]
    ''')
    scoped("lessons", "test_active_lessons_resolve_state_before_capping", '''
        # Check the matching retirement, regardless of its append position.
        retirement = next(row for row in ledger.entries() if row["event"] == "lesson_retired"
                          and row["repo"] == repo and row["lesson_id"] == "6")
        assert retirement["reason"] == "Enforced in code"
    ''')
    scoped("lessons", "test_active_lessons_resolve_state_before_capping", '''
        # Check the edited payload by ID, without pinning unrelated fields.
        edited = next(row for row in lessons if row["lesson_id"] == "0")
        assert edited["correction"] == "Edited correction"
        assert edited["rationale"] == "Edited reason"
    ''')
    scoped("sandbox", "test_sandbox_lifecycle_through_shipping", '''
        # Reject an extra build or repair, and check which turns share a session.
        assert len(builder.calls) == 3
        assert builder.sessions[0] is not builder.sessions[1]
        assert builder.sessions[2] is builder.sessions[1]
    ''')
    scoped("sandbox", "test_preserves_failed_builder_work_before_teardown", '''
        # Repeated observations are fine; reject auditing a second head before teardown.
        assert audit_heads and len(set(audit_heads)) == 1
    ''')


@then("the guard comments explain the merge PUT at call 11, the 2 or 3 PR views, the 2 findings, and the 1, 3, and 4 comment posts")
def check_missed_sites(scoped):
    clean = "test_ship_handles_only_clean_enable_rejection"
    scoped("ship", clean, '''
        # The merge PUT is call 11: reject extra pre-merge round trips.
        assert merged is not None and len(calls) == 11
    ''')
    scoped("ship", clean, '''
        # Only the verified path gets the fallback revalidation read; reject extra PR views.
        assert sum(cmd[:4] == ["gh", "pr", "view", "42"] for cmd in calls) == (3 if verified else 2)
    ''')
    scoped("ship", "test_watch_polls_then_disarms_on_blockers", '''
        # Reject extra findings from human comments or stale heads.
        assert len(findings) == 2 and "fix this" in findings[1]
    ''')
    for function, what, count in (
        ("test_first_plan_posts_comment", "the first plan", 1),
        ("test_audit_prescription_posts_before_amended_plan", "the two plans and prescription", 3),
        ("test_amended_plan_after_loop_diagnosis_posts_comment", "the three plans and prescription", 4),
    ):
        verb = "posts" if count == 1 else "post"
        scoped("plan_comments", function,
               f"# Only {what} {verb}: reject duplicate or unsolicited comments.\nassert len(posted) == {count}")


@then("all 19 documented guards and their comments remain unchanged")
def check_deliberate_keeps(scoped):
    # Single excerpts may contain multiple assertions that share a guard comment.
    scoped("ship", "test_ship_handles_only_clean_enable_rejection", '''
        # The enable is the sixth gh call: the expected reads ran
        # first and no extra round trip slipped in before it.
        assert len(calls) == 6
    ''')
    scoped("ship", "test_watch_polls_then_disarms_on_blockers", '''
        # Watch polling made exactly the expected gh calls across the two
        # rounds: no extra round trips.
        assert len(calls) == 6
    ''')
    scoped("spend", "test_task_cost_stops_inside_sdk_tool_loop", '''
        # Exactly two model calls: the first response and the crossing
        # response — the run stopped at the cap with no extra calls.
        assert len(calls) == 2
        assert tool_calls == [1]  # the crossing response's tool never runs
    ''')
    scoped("spend", "test_tracker_accumulates_per_role", '''
        # The dict equalities below are guards, not literals: each snapshot
        # dict must carry exactly these dimensions — an extra key would mean
        # a new cost dimension leaking into the ledger.
        assert snap["by_model"]["gpt-6-2-sol"] == {
            "input": 1_500_000, "cached": 500_000, "output": 100_000,
        }
        # by_role splits the same calls by role, with dollars per role.
        assert snap["by_role"]["planner"] == {
            "input": 1_000_000, "cached": 0, "output": 0, "usd": pytest.approx(2.0),
        }
        assert snap["by_role"]["builder"] == {
            "input": 500_000, "cached": 500_000, "output": 100_000,
            "usd": pytest.approx(2.05),
        }
    ''')
    scoped("spend", "test_snapshot_carries_by_role_alongside_by_model", '''
        # Whole-dict equalities: the snapshot carries exactly this model and
        # this role — no extra model or role may appear.
        assert snap["by_model"] == {"gpt-5-4-mini": {"input": 1_000_000, "cached": 0, "output": 0}}
        assert snap["by_role"] == {
            "reviewer": {"input": 1_000_000, "cached": 0, "output": 0, "usd": pytest.approx(0.83)}
        }
    ''')
    scoped("spend", "test_role_switch_shows_as_cost_change_in_role_bucket", '''
        # Exact dict: the reviewer bucket carries exactly these dimensions
        # after the switch — the amounts are the cost-change evidence.
        assert snap["by_role"]["reviewer"] == {
            "input": 0, "cached": 0, "output": 2_000_000, "usd": pytest.approx(14.95),
        }
    ''')
    builder_gate = "test_builder_recovers_or_reports_each_pytest_failure"
    scoped("builder_gate", builder_gate, '''
        # The recovery consulted the reviewer exactly once: a review is
        # required for the recovery, and no second review round ran.
        assert len(roles["reviewer"].calls) == 1
    ''')
    scoped("builder_gate", builder_gate, '''
        # Two builder turns: the initial build and the retry after the audit
        # — no third turn, no missing retry.
        assert len(builder.calls) == 2
    ''')
    lifecycle = "test_sandbox_lifecycle_through_shipping"
    scoped("sandbox", lifecycle, '''
        # One builder attempt, then the sandbox failure stopped the run:
        # no retry after a sandbox failure.
        assert len(builder.calls) == 1
    ''')
    # The exact three-turn guard stays; the separately scoped session check now checks identity.
    scoped("sandbox", lifecycle, '''
        # Three builder turns (empty, build, repair) on two
        # sessions: each new builder invocation gets a fresh
        # session, and the repair reuses the build's session.
        # Reject an extra build or repair, and check which turns share a session.
        assert len(builder.calls) == 3
    ''')
    scoped("table_ledger", "test_repair_shell_audit_and_counts_in_jsonl", '''
        # Round-trip kept every row exactly once: the multiset of commands
        # is the four recorded, no loss and no duplication.
        assert Counter(row["command"] for row in rows) == Counter([
            "pip index versions alpha",
            "python -m pip index versions beta",
            "python3 -m pip index versions gamma | head",
            "pip index versions delta https://<redacted>@example.com/?<redacted>",
        ])
    ''')
    scoped("operator_modes", "test_issue_270_signed_deliveries_start_one_attempt", '''
        # Three duplicate deliveries were staged — labeled, reconcile, edited
        # — so the loop below checks every dedup path.
        assert len(duplicates) == 3
    ''')
    scoped("dispatch", "test_handoff_skips_closed_trigger_and_starts_next_open_issue", '''
        # is_open was called once per admitted issue, in scan order: each
        # issue checked exactly once, none skipped or re-checked.
        assert is_open.call_args_list == [((41,), {}), ((42,), {}), ((43,), {})]
    ''')
    scoped("sequential", "test_next_agent_gets_matched_call_and_result_pair", '''
        # The builder ran exactly once in prepare mode: no re-plan loop,
        # no retry.
        assert len(roles["builder"].calls) == 1
    ''')
    scoped("builder_shell_audit_acceptance", "check_no_output", '''
        # Exactly these fields: an extra field (stdout, stderr, a denial
        # reason) would leak builder output into the ledger.
        assert allowed_record.keys() == {"event", "command", "decision", "issue_number", "ts"}
    ''')
    scoped("budget_stop_acceptance", "task_stop", '''
        # Exactly one output — the plan: the stall happened after the plan
        # was verified and before the builder ran.
        assert len(stalled.outputs) == 1
    ''')
