"""Spend tracking: pricing from API-reported usage, tracker totals,
milestone callbacks, restore from ledger events.

Prices are $ per 1M tokens: gpt-5.4-mini (Data Zone Standard) $0.83 in /
$0.09 cached / $4.95 out. All usage is faked; no network.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from unittest.mock import Mock

import pytest

from conftest import require_crew


@pytest.fixture
def spend_mod():
    return require_crew("spend")


@pytest.fixture(autouse=True)
def clean_tracker(spend_mod):
    spend_mod.reset_spend()
    spend_mod.TRACKER.on_milestone = None
    yield
    spend_mod.reset_spend()
    spend_mod.TRACKER.on_milestone = None


# --- pricing -----------------------------------------------------------

MINI_IN = {"input_token_count": 1_000_000}
MINI_OUT = {"output_token_count": 1_000_000}


def test_mini_input_price(spend_mod):
    assert spend_mod.price_usd("gpt-5-4-mini", MINI_IN) == pytest.approx(0.83)


def test_mini_output_price(spend_mod):
    assert spend_mod.price_usd("gpt-5-4-mini", MINI_OUT) == pytest.approx(4.95)


def test_cached_input_at_cached_rate(spend_mod):
    usage = {"input_token_count": 1_000_000, "cache_read_input_token_count": 1_000_000}
    assert spend_mod.price_usd("gpt-5-4-mini", usage) == pytest.approx(0.09)


def test_mixed_usage(spend_mod):
    usage = {
        "input_token_count": 1_000_000,
        "cache_read_input_token_count": 500_000,
        "output_token_count": 100_000,
    }
    # (500k x $0.83 + 500k x $0.09 + 100k x $4.95) / 1M = 0.415 + 0.045 + 0.495
    assert spend_mod.price_usd("gpt-5-4-mini", usage) == pytest.approx(0.955)


def test_reasoning_tokens_not_double_counted(spend_mod):
    # reasoning_output_token_count is a subset of output_token_count.
    usage = {
        "output_token_count": 100_000,
        "reasoning_output_token_count": 90_000,
    }
    assert spend_mod.price_usd("gpt-5-4-mini", usage) == pytest.approx(0.495)


def test_none_and_empty_usage_cost_zero(spend_mod):
    assert spend_mod.price_usd("gpt-5-4-mini", None) == 0.0
    assert spend_mod.price_usd("gpt-5-4-mini", {}) == 0.0
    assert spend_mod.price_usd("gpt-5-4-mini", {"input_token_count": None}) == 0.0


def test_cached_capped_at_input(spend_mod):
    # A malformed report claiming more cached than input: cap it.
    usage = {"input_token_count": 100, "cache_read_input_token_count": 1_000_000}
    assert spend_mod.price_usd("gpt-5-4-mini", usage) == pytest.approx(0.09 * 100 / 1_000_000)


def test_dotted_model_name_maps(spend_mod):
    # The API reports "gpt-5.4-mini"; the deployment is "gpt-5-4-mini".
    assert spend_mod.price_usd("gpt-5.4-mini", MINI_IN) == pytest.approx(0.83)


def test_versioned_model_name_maps(spend_mod):
    # The Responses API reports the versioned deployment name
    # "gpt-5.4-mini-2026-03-17"; it prices at mini rates, not the
    # Astra fallback (Nov 27: the #75 retry logged the Astra warning
    # and overstated spend ~10x).
    assert spend_mod.price_usd("gpt-5.4-mini-2026-03-17", MINI_IN) == pytest.approx(0.83)


@pytest.mark.parametrize(
    ("total_input", "expected"),
    [(271_999, 0.1694499), (272_000, 0.16945), (272_001, 0.2639002)],
)
def test_luna_prices_whole_call_by_total_input(spend_mod, total_input, expected):
    usage = {
        "input_token_count": total_input,
        "cache_read_input_token_count": 100_000,
        "cache_creation_input_token_count": 50_000,
        "output_token_count": 300_000,
    }
    assert spend_mod.price_usd("gpt-6-luna", usage) == pytest.approx(expected, abs=1e-10, rel=0)


SOL_IN = {"input_token_count": 1_000_000}
SOL_OUT = {"output_token_count": 1_000_000}


def test_sol_input_price(spend_mod):
    assert spend_mod.price_usd("gpt-6-2-sol", SOL_IN) == pytest.approx(2.0)


def test_sol_output_price(spend_mod):
    assert spend_mod.price_usd("gpt-6-2-sol", SOL_OUT) == pytest.approx(10.0)


def test_sol_cached_input_price(spend_mod):
    usage = {"input_token_count": 1_000_000, "cache_read_input_token_count": 1_000_000}
    assert spend_mod.price_usd("gpt-6-2-sol", usage) == pytest.approx(0.10)


@pytest.mark.parametrize(
    ("model", "cache_writes", "expected"),
    [
        ("gpt-6-2-sol", 1_000_000, 3.525),
        ("gpt-6.2-sol-2026-11-17", 2_000_000, 3.775),  # capped at 1.5M
        ("gpt-6-2-sol", None, 3.025),
        ("gpt-6-2-sol", -1, 3.025),
        ("gpt-5-4-mini", 1_000_000, 1.2675),  # regular input rate for writes
    ],
)
def test_sol_cache_write_input_price(spend_mod, model, cache_writes, expected):
    usage = {
        "input_token_count": 1_750_000,
        "cache_read_input_token_count": 250_000,
        "cache_creation_input_token_count": cache_writes,
    }
    assert spend_mod.price_usd(model, usage) == pytest.approx(expected)


def test_sol_dotted_and_versioned_names_map(spend_mod):
    # The API reports "gpt-6.2-sol" (and the versioned deployment name);
    # both price at Sol rates, not the Astra fallback.
    assert spend_mod.price_usd("gpt-6.2-sol", SOL_IN) == pytest.approx(2.0)
    assert spend_mod.price_usd("gpt-6.2-sol-2026-11-17", SOL_IN) == pytest.approx(2.0)


def test_sol_test_deployment_name_maps(spend_mod):
    # The Nov 27 trial deployment gpt-6-2-sol-test prices at Sol rates.
    assert spend_mod.price_usd("gpt-6-2-sol-test", SOL_IN) == pytest.approx(2.0)


@pytest.mark.parametrize("model", ["gpt-9-2-mystery", None])
@pytest.mark.parametrize("usage", [None, {"input_token_count": 1, "cache_creation_input_token_count": 1}])
def test_unknown_deployment_has_no_price(spend_mod, model, usage, monkeypatch):
    # The catalog fetch is faked: "not in the catalog" (None), so no
    # network is touched and the lookup still fails loudly.
    monkeypatch.setattr(spend_mod._prices, "fetch_deployment_rates", lambda key: None)
    with pytest.raises(ValueError, match="No price for deployment"):
        spend_mod.price_usd(model, usage)
    with pytest.raises(ValueError, match="No price for deployment"):
        spend_mod.record_usage(model, usage)
    assert spend_mod.TRACKER.snapshot() == {"usd": 0.0, "by_model": {}, "by_role": {}}


# --- pricing lookup widens on demand (issue #292) ---------------------

def _catalog_items():
    """Fake Retail Prices items for a model the table does not know."""
    return [
        {"meterName": "Llama 4 Maverick 17B Inp Dzone Tokens", "retailPrice": 0.00025, "unitOfMeasure": "1K"},
        {"meterName": "Llama 4 Maverick 17B Outp Dzone Tokens", "retailPrice": 0.001, "unitOfMeasure": "1K"},
    ]


def test_missing_model_gets_added_on_demand(spend_mod, monkeypatch, tmp_path):
    # A model not in the table is fetched from the catalog and added
    # (in memory, and persisted to the table file) instead of
    # erroring — no hand edit to a map. The persist goes to a tmp
    # path so the test never touches the repo's table file, and the
    # added row is removed afterwards so later tests still see the
    # model as unknown.
    monkeypatch.setattr(spend_mod, "_PRICE_TABLE_PATH", tmp_path / "model_prices.json")
    monkeypatch.setattr(spend_mod._prices, "fetch_deployment_rates",
                        lambda key: spend_mod._prices.rates_for_deployment(_catalog_items(), key))
    assert "llama-4-maverick-17b" not in spend_mod._PRICES_USD_PER_MILLION
    try:
        row = spend_mod.deployment_prices("llama-4-maverick-17b")
        assert row == {"input": 0.25, "cached_input": 0.25, "cache_write_input": 0.25, "output": 1.0}
        # Priced from the new row, and a second lookup hits the table.
        assert spend_mod.price_usd("llama-4-maverick-17b", {"input_token_count": 1_000_000}) == pytest.approx(0.25)
        # Persisted to the file (best-effort): the tmp table has it.
        written = json.loads((tmp_path / "model_prices.json").read_text())
        assert written["usd_per_million_tokens"]["llama-4-maverick-17b"] == row
    finally:
        spend_mod._PRICES_USD_PER_MILLION.pop("llama-4-maverick-17b", None)
        spend_mod._UNPRICED.discard("llama-4-maverick-17b")


def test_unselected_models_are_not_added(spend_mod, monkeypatch):
    # The widening fetches only the selected deployment. Other
    # catalog models (here, grok-4, which is in the same fake
    # catalog) are not added — the table stays small.
    items = _catalog_items() + [
        {"meterName": "Grok-4 Inp DZone Tokens", "retailPrice": 0.003, "unitOfMeasure": "1K"},
        {"meterName": "Grok-4 Outp DZone Tokens", "retailPrice": 0.0165, "unitOfMeasure": "1K"},
    ]
    monkeypatch.setattr(spend_mod._prices, "fetch_deployment_rates",
                        lambda key: spend_mod._prices.rates_for_deployment(items, key))
    monkeypatch.setattr(spend_mod, "_persist_prices", lambda: None)
    try:
        spend_mod.deployment_prices("llama-4-maverick-17b")
        assert "llama-4-maverick-17b" in spend_mod._PRICES_USD_PER_MILLION
        assert "grok-4" not in spend_mod._PRICES_USD_PER_MILLION
    finally:
        spend_mod._PRICES_USD_PER_MILLION.pop("llama-4-maverick-17b", None)
        spend_mod._UNPRICED.discard("llama-4-maverick-17b")


def test_failed_lookup_is_cached_for_the_process(spend_mod, monkeypatch):
    # A deployment the catalog does not know fetches once, then the
    # miss is cached — the middleware checks the price before every
    # call, and a re-fetch per call would re-run the ~1 minute
    # catalog sweep each time.
    calls: list = []
    def fake_fetch(key):
        calls.append(key)
        return None
    monkeypatch.setattr(spend_mod._prices, "fetch_deployment_rates", fake_fetch)
    for _ in range(3):
        with pytest.raises(ValueError, match="No price for deployment"):
            spend_mod.deployment_prices("gpt-9-2-mystery")
    assert calls == ["gpt-9-2-mystery"]


def test_existing_models_keep_their_rates(spend_mod, monkeypatch):
    # Bundled models are never overwritten by a fetch: the
    # lookup hits the table first and never calls the catalog.
    calls: list = []
    monkeypatch.setattr(spend_mod._prices, "fetch_deployment_rates",
                        lambda key: calls.append(key) or {"input": 99.0, "cached_input": 99.0,
                                                         "cache_write_input": 99.0, "output": 99.0})
    assert spend_mod.deployment_prices("gpt-6-2-sol") == {
        "input": 2.0, "cached_input": 0.1, "cache_write_input": 2.5, "output": 10.0,
    }
    assert spend_mod.deployment_prices("deepseek-v4") == {
        "input": 1.925, "cached_input": 0.165, "cache_write_input": 1.925, "output": 3.828,
    }
    assert calls == []


# --- per-role breakdown (issue #293) ----------------------------------

def test_tracker_accumulates_per_role(spend_mod):
    tracker = spend_mod.SpendTracker()
    # Planner on Sol: 1M input tokens.
    tracker.record("gpt-6-2-sol", SOL_IN, role="planner")
    # Builder on Sol: 1M input (500k cached) + 100k output.
    tracker.record(
        "gpt-6-2-sol",
        {"input_token_count": 1_000_000, "cache_read_input_token_count": 500_000,
         "output_token_count": 100_000},
        role="builder",
    )
    assert tracker.total_usd() == pytest.approx(2.0 + 1.05 + 1.0)
    snap = tracker.snapshot()
    # by_model still aggregates across roles, unchanged.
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


def test_snapshot_carries_by_role_alongside_by_model(spend_mod):
    tracker = spend_mod.SpendTracker()
    tracker.record("gpt-5-4-mini", MINI_IN, role="reviewer")
    snap = tracker.snapshot()
    assert set(snap) == {"usd", "by_model", "by_role"}
    assert snap["by_model"] == {"gpt-5-4-mini": {"input": 1_000_000, "cached": 0, "output": 0}}
    assert snap["by_role"] == {
        "reviewer": {"input": 1_000_000, "cached": 0, "output": 0, "usd": pytest.approx(0.83)}
    }


def test_role_switch_shows_as_cost_change_in_role_bucket(spend_mod):
    # The reviewer switches from Sol to mini mid-process. The role
    # bucket aggregates across both models, so the cheaper second
    # call is visible as a smaller increment for the same tokens —
    # the evidence a model switch needs. Two Sol calls would cost
    # $20.00; Sol then mini costs $14.95.
    tracker = spend_mod.SpendTracker()
    tracker.record("gpt-6-2-sol", SOL_OUT, role="reviewer")  # $10.00
    assert tracker.snapshot()["by_role"]["reviewer"]["usd"] == pytest.approx(10.0)
    tracker.record("gpt-5-4-mini", MINI_OUT, role="reviewer")  # $4.95
    snap = tracker.snapshot()
    assert snap["by_role"]["reviewer"] == {
        "input": 0, "cached": 0, "output": 2_000_000, "usd": pytest.approx(14.95),
    }
    # by_model still splits by model, unchanged.
    assert snap["by_model"]["gpt-6-2-sol"]["output"] == 1_000_000
    assert snap["by_model"]["gpt-5-4-mini"]["output"] == 1_000_000


@pytest.mark.parametrize("role", [None, "", "   "])
def test_untagged_calls_land_in_unknown_role(spend_mod, role):
    # Every dollar is accounted for in by_role: a call with no role
    # is attributed to "unknown" instead of vanishing.
    tracker = spend_mod.SpendTracker()
    tracker.record("gpt-5-4-mini", MINI_IN, role=role)
    assert tracker.snapshot()["by_role"] == {
        "unknown": {"input": 1_000_000, "cached": 0, "output": 0, "usd": pytest.approx(0.83)}
    }


def test_reset_clears_by_role(spend_mod):
    tracker = spend_mod.SpendTracker()
    tracker.record("gpt-6-2-sol", SOL_IN, role="planner")
    tracker.reset()
    assert tracker.snapshot() == {"usd": 0.0, "by_model": {}, "by_role": {}}
    assert tracker.total_usd() == pytest.approx(0.0)


# --- tracker -----------------------------------------------------------

def test_tracker_accumulates_and_snapshots(spend_mod):
    tracker = spend_mod.SpendTracker()
    tracker.record("gpt-5-4-mini", MINI_IN)
    tracker.record("gpt-5-4-mini", MINI_OUT)
    assert tracker.total_usd() == pytest.approx(5.78)
    snap = tracker.snapshot()
    assert snap["usd"] == pytest.approx(5.78)
    assert snap["by_model"]["gpt-5-4-mini"]["input"] == 1_000_000
    assert snap["by_model"]["gpt-5-4-mini"]["output"] == 1_000_000


def test_stop_line_is_95_percent(spend_mod):
    tracker = spend_mod.SpendTracker(limit_usd=200.0)
    assert tracker.stop_threshold_usd() == pytest.approx(190.0)
    assert tracker.should_stop() is False
    # 38,383,839 output tokens x $4.95 / 1M ≈ $190.00
    tracker.record("gpt-5-4-mini", {"output_token_count": 38_383_839})
    assert tracker.total_usd() == pytest.approx(190.0)
    assert tracker.should_stop() is True


def test_milestone_callback_fires_per_five_dollars(spend_mod):
    fired: list[float] = []
    tracker = spend_mod.SpendTracker(
        on_milestone=lambda usd, snap: fired.append(usd)
    )
    # 2,424,243 output tokens x $4.95 / 1M ≈ $12.00
    tracker.record("gpt-5-4-mini", {"output_token_count": 2_424_243})  # $12.00
    assert fired == [pytest.approx(12.0), pytest.approx(12.0)]
    # 1,010,101 output tokens x $4.95 / 1M ≈ $5.00
    tracker.record("gpt-5-4-mini", {"output_token_count": 1_010_101})  # +$5.00
    assert len(fired) == 3  # crossed $15
    assert fired[-1] == pytest.approx(17.0)


def test_milestone_not_fired_below_boundary(spend_mod):
    fired: list[float] = []
    tracker = spend_mod.SpendTracker(
        on_milestone=lambda usd, snap: fired.append(usd)
    )
    tracker.record("gpt-5-4-mini", {"output_token_count": 100_000})  # $0.50
    assert fired == []


def test_reset_seeds_and_clears(spend_mod):
    spend_mod.record_usage("gpt-5-4-mini", MINI_IN)
    assert spend_mod.spent_usd() == pytest.approx(0.83)
    spend_mod.reset_spend(starting_usd=25.0)
    assert spend_mod.spent_usd() == pytest.approx(25.0)
    spend_mod.record_usage("gpt-5-4-mini", MINI_OUT)
    assert spend_mod.spent_usd() == pytest.approx(29.95)


# --- restore -----------------------------------------------------------

def test_restore_takes_last_spend_event(spend_mod):
    tracker = spend_mod.SpendTracker()
    entries = [
        {"event": "task_started", "task": "x"},
        {"event": "spend", "usd": 12.5},
        {"event": "task_finished", "task": "x"},
        {"event": "spend", "usd": 47.25},
    ]
    assert tracker.restore(entries) == pytest.approx(47.25)


def test_restore_never_lowers_the_total(spend_mod):
    tracker = spend_mod.SpendTracker()
    tracker.record("gpt-5-4-mini", MINI_OUT)  # $4.95
    assert tracker.restore([{"event": "spend", "usd": 3.0}]) == pytest.approx(4.95)


def test_restore_ignores_missing_or_bad_events(spend_mod):
    tracker = spend_mod.SpendTracker()
    assert tracker.restore([]) == pytest.approx(0.0)
    assert tracker.restore([{"event": "spend"}]) == pytest.approx(0.0)
    assert tracker.restore([{"event": "spend", "usd": "lots"}]) == pytest.approx(0.0)


def test_module_helpers_round_trip(spend_mod):
    spend_mod.reset_spend(starting_usd=10.0)
    spend_mod.record_usage("gpt-5-4-mini", MINI_IN)  # +$0.83
    assert spend_mod.spent_usd() == pytest.approx(10.83)
    spend_mod.restore_spend([{"event": "spend", "usd": 50.0}])
    assert spend_mod.spent_usd() == pytest.approx(50.0)


# --- wiring: tools and orchestration read the tracker -----------------

def test_run_task_refuses_when_tracked_spend_over_line(spend_mod, monkeypatch):
    import asyncio
    from unittest import mock

    from agent_framework import AgentResponse, Content, Message

    orch_mod = require_crew("orchestration")
    config_mod = require_crew("config")
    config = config_mod.CrewConfig(
        foundry_project_endpoint="https://foundry-gpt-vaxvu3c2.services.ai.azure.com/api/projects/crew"
    )

    def _resp(text):
        return AgentResponse(
            messages=[Message(role="assistant", contents=[Content.from_text(text)])],
            response_id="resp-done",
        )

    roles = {}
    for name in ("planner", "builder", "reviewer", "merger"):
        # Plain MagicMock agent: only .run is async. A bare AsyncMock
        # would make .create_session async too, leaving an unawaited
        # coroutine behind.
        agent = mock.MagicMock()
        agent.run = mock.AsyncMock(return_value=_resp("done"))
        roles[name] = agent
    monkeypatch.setattr(orch_mod, "_plan_read_problem", lambda response: None)
    monkeypatch.setattr(orch_mod, "count_tool_calls", lambda response: 1)
    monkeypatch.setattr(orch_mod, "_verify_builder_pr", lambda repo, branch: orch_mod.tools.TaskPR(branch, 42, "a" * 40))
    # Under the line: runs.
    outputs = asyncio.run(orch_mod.run_task(roles, "[prepare] do it", config))
    assert [str(o) for o in outputs] == ["done"] * 4
    # Over the line: refuses before any model call.
    spend_mod.reset_spend(starting_usd=190.0)
    with pytest.raises(RuntimeError, match="crew stopped before starting"):
        asyncio.run(orch_mod.run_task(roles, "do it", config))


@pytest.fixture
def task_runner(tmp_path, monkeypatch):
    main = require_crew("__main__")
    ledger = main.Ledger(tmp_path / "ledger.jsonl")
    monkeypatch.setattr(main, "ensure_task_branch", lambda branch, ledger_path: branch)
    # Settlement is a no-op for these one-shot runs; record the calls
    # so the tests can tell a done settle from a stall settle.
    monkeypatch.setattr(main, "_settle_task_issue", Mock(return_value=False))
    return main, ledger


def _done_settles(main):
    """_settle_task_issue calls that settled a run as done (not stalled/failed)."""
    return [c for c in main._settle_task_issue.call_args_list
            if not c.kwargs.get("stalled") and not c.kwargs.get("failed")]


def _approve_attempt(review, ledger, monkeypatch):
    from crew.tools import TaskPR

    head = "a" * 40
    review.target = TaskPR(review.branch, 1, head)
    review.before = len(ledger.sign_offs(1))
    monkeypatch.setattr(TaskPR, "verify", Mock())
    ledger.record("review_sign_off", pr_number=1, verdict="approved", head_sha=head)


@pytest.mark.parametrize("followup_tokens", [200_000, 250_000])
def test_task_cost_stops_inside_sdk_tool_loop(task_runner, monkeypatch, spend_mod, followup_tokens):
    from agent_framework import Agent, ChatResponse, Content, Message, tool
    from agent_framework_openai import RawOpenAIChatClient

    main, ledger = task_runner
    spend_mod.reset_spend(starting_usd=40)
    calls = []
    tool_calls = []

    @tool
    def read_example() -> str:
        """Read an offline example."""
        tool_calls.append(1)
        return "example"

    async def fake_response(self, messages, **kwargs):
        calls.append(messages)
        first = len(calls) == 1
        return ChatResponse(
            messages=[Message(role="assistant", contents=[Content.from_function_call(
                call_id=f"call-{len(calls)}", name="read_example", arguments={},
            )])],
            model="gpt-6.2-sol",
            usage_details={"output_token_count": 100_000 if first else followup_tokens},
        )

    monkeypatch.setattr(RawOpenAIChatClient, "_inner_get_response", fake_response)
    client = require_crew("clients").CountingChatClient(model="gpt-6-2-sol", api_key="<offline-test>")
    later = Mock()
    roles = {"planner": Agent(client, name="planner", tools=[read_example]), "builder": later}
    monkeypatch.setattr(main, "build_roles", lambda cfg: roles)
    # A cap stall settles via report_stalled; keep it off the network.
    monkeypatch.setattr(main, "report_stalled", Mock(return_value="https://example/2"))
    config = main.CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")

    assert main.run_one_task(config, ledger, "costly task") == 1
    started, failed, checkpoint = ledger.entries()
    # The router turns a cost-limit hit into a cap stall (not a
    # failure): it names the cap, the node, and the routing trace.
    assert failed["event"] == "task_stalled"
    assert failed["reason"] == "task_cap_exceeded"
    assert "task_cost_limit" in failed["evidence"]
    assert len(calls) == 2
    assert tool_calls == [1]  # the crossing response's tool never runs
    later.create_session.assert_not_called()
    total = 41 + followup_tokens / 100_000
    assert checkpoint["event"] == "spend"
    assert checkpoint["usd"] == pytest.approx(total)
    spend_mod.check_task_cost()  # no failed attempt state leaked

    async def next_workflow(roles, task, config, *, review, lessons, diagnose=None, audit=None, comment=None):
        spend_mod.record_usage("gpt-6-2-sol", {"output_token_count": 100_000})
        spend_mod.check_task_cost()
        _approve_attempt(review, ledger, monkeypatch)
        return ["done"]

    assert _done_settles(main) == []
    monkeypatch.setattr(main, "run_task", next_workflow)
    assert main.run_one_task(config, ledger, "next task") == 0
    [done] = _done_settles(main)
    assert f"PR: https://github.com/{main.CrewConfig.repo}/pull/1" in done.args[2]
    assert f"Head SHA: `{'a' * 40}`" in done.args[2]
    assert ledger.entries()[-1]["usd"] == pytest.approx(total + 1)


def test_task_deadline_cancels_pending_workflow(task_runner, monkeypatch, spend_mod):
    import asyncio

    main, ledger = task_runner
    cancelled = []

    async def pending(*args, **kwargs):
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    monkeypatch.setattr(main, "run_task", pending)
    monkeypatch.setattr(main, "build_roles", lambda config: {})
    config = main.CrewConfig(ledger_path=str(ledger.path), task_time_limit_minutes=0.002)
    assert main.run_one_task(config, ledger, "pending task") == 1
    assert cancelled == [True]
    assert ledger.entries()[-2]["reason"] == "task_time_limit"
    assert ledger.entries()[-1]["event"] == "spend"
    assert spend_mod.remaining_task_seconds() is None

    async def next_workflow(*args, review, lessons, diagnose=None, audit=None, comment=None):
        assert spend_mod.remaining_task_seconds() > 0
        _approve_attempt(review, ledger, monkeypatch)
        return ["done"]

    assert _done_settles(main) == []
    monkeypatch.setattr(main, "run_task", next_workflow)
    assert main.run_one_task(config, ledger, "next task") == 0
    [done] = _done_settles(main)
    assert f"PR: https://github.com/{main.CrewConfig.repo}/pull/1" in done.args[2]
    assert f"Head SHA: `{'a' * 40}`" in done.args[2]


def test_task_deadline_bounds_branch_subprocess(task_runner, monkeypatch, spend_mod):
    from unittest.mock import Mock

    main, ledger = task_runner
    tools = require_crew("tools")
    monkeypatch.setattr(main, "ensure_task_branch", tools.ensure_task_branch)
    build_roles = Mock()
    monkeypatch.setattr(main, "build_roles", build_roles)
    monkeypatch.setattr(spend_mod, "monotonic", lambda: 100.0)

    def timeout(*, timeout):
        assert timeout == pytest.approx(60)
        raise tools.subprocess.TimeoutExpired("git", timeout)

    proc = Mock(pid=1234)
    proc.communicate.side_effect = timeout
    popen = Mock(return_value=proc)
    killpg = Mock()
    monkeypatch.setattr(tools.subprocess, "Popen", popen)
    monkeypatch.setattr(tools.os, "killpg", killpg)
    config = main.CrewConfig(ledger_path=str(ledger.path), task_time_limit_minutes=1)
    assert main.run_one_task(config, ledger, "branch timeout") == 1
    assert ledger.entries()[-2]["reason"] == "task_time_limit"
    build_roles.assert_not_called()
    assert popen.call_args.kwargs["start_new_session"] is True
    killpg.assert_called_once_with(1234, tools.signal.SIGKILL)
    proc.stdout.close.assert_called_once()
    proc.stderr.close.assert_called_once()
    proc.wait.assert_called_once_with(timeout=0.25)


def test_command_timeout_kills_descendant_after_leader_exits(tmp_path):
    import os
    import sys
    import time

    if sys.platform != "linux":
        pytest.skip("uses /proc to distinguish a killed orphan from a live process")
    tools = require_crew("tools")
    pids = tmp_path / "pids"
    # The descendant keeps both pipes open after the leader exits. Limit
    # its lifetime even if _run regresses, and clean up on assertion failure.
    script = (
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(5)'])\n"
        "Path(sys.argv[1]).write_text(f'{os.getpid()} {child.pid}')\n"
    )
    start = time.monotonic()
    try:
        with pytest.raises(RuntimeError, match="command timed out"):
            tools._run([sys.executable, "-c", script, str(pids)], timeout=0.75)
        assert time.monotonic() - start < 2
        leader, child = (int(pid) for pid in pids.read_text().split())
        assert not os.path.exists(f"/proc/{leader}")  # direct child reaped

        def child_running():
            from pathlib import Path
            try:
                return Path(f"/proc/{child}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
            except FileNotFoundError:
                return False

        until = time.monotonic() + 1
        while child_running() and time.monotonic() < until:
            time.sleep(0.01)
        assert not child_running()
    finally:
        if pids.exists():
            try:
                os.killpg(int(pids.read_text().split()[0]), tools.signal.SIGKILL)
            except ProcessLookupError:
                pass


def _fake_gh(directory):
    reached = directory / "fake-gh-reached"
    executable = directory / "gh"
    executable.write_text(f"#!/bin/sh\n: > {shlex.quote(str(reached))}\nexit 42\n")
    executable.chmod(0o700)
    return executable, reached


def test_pytest_launcher_blocks_gh_even_when_exit_is_ignored(tmp_path, monkeypatch):
    # Only one pytest path remains: run_pytest. The shell policy denies
    # pytest outright (issue #199) — a test run through the framework
    # shell would lose the gh stub and token strip, so there is no
    # second launcher to contain anymore.
    tools = require_crew("tools")
    tokens = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
              "GITHUB_ENTERPRISE_TOKEN", "REVIEWER_GITHUB_TOKEN")
    for name in tokens:
        monkeypatch.setenv(name, "offline-placeholder")
    inherited_config = tmp_path / "inherited-config"
    inherited_config.mkdir()
    (inherited_config / "hosts.yml").write_text("offline-placeholder")
    monkeypatch.setenv("GH_CONFIG_DIR", str(inherited_config))
    _, reached = _fake_gh(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    parent_path = os.environ["PATH"]

    # Use the launcher's PATH stub, not the suite's Popen fixture.
    probe = tmp_path / "test_probe.py"
    completed = tmp_path / "probe-completed"
    probe.write_text(
        "import os, subprocess\nfrom pathlib import Path\n"
        "def test_probe():\n"
        f"    assert all(name not in os.environ for name in {tokens!r})\n"
        "    config = Path(os.environ['GH_CONFIG_DIR'])\n"
        f"    assert config != Path({str(inherited_config)!r})\n"
        "    assert config.is_dir() and not list(config.iterdir())\n"
        "    subprocess.run(['gh', '--version'], check=False)\n"
        f"    Path({str(completed)!r}).touch()\n"
    )
    args = f"--noconftest {shlex.quote(str(probe))}"
    with pytest.raises(RuntimeError, match="pytest attempted to launch gh"):
        tools.run_pytest(args)
    assert completed.exists()
    assert not reached.exists()
    assert all(os.environ[name] == "offline-placeholder" for name in tokens)
    assert os.environ["GH_CONFIG_DIR"] == str(inherited_config)
    assert os.environ["PATH"] == parent_path


def test_offline_guard_fails_teardown_on_caught_gh_attempts(tmp_path, repo_root):
    gh, reached = _fake_gh(tmp_path)
    (tmp_path / "conftest.py").write_bytes((repo_root / "tests/conftest.py").read_bytes())
    (tmp_path / "test_probe.py").write_text(
        "import subprocess\n"
        "def test_probe():\n"
        "    for launch in (subprocess.Popen, subprocess.run):\n"
        f"        for command in ('gh', {str(gh)!r}):\n"
        "            try:\n"
        "                launch([command, '--version'])\n"
        "            except RuntimeError:\n"
        "                pass\n"
    )
    env = {**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"]}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "test_probe.py"],
        cwd=tmp_path, env=env, check=False, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 1
    assert "4 unmocked gh subprocess attempt(s) blocked" in result.stdout
    assert "1 passed, 1 error" in result.stdout
    assert not reached.exists()
