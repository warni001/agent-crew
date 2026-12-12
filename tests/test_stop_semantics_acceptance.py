"""Stop semantics: deadline between model calls, invalid stop config (issue #492).

```gherkin
Feature: The hard deadline stops paid work between model calls (in Gherkin)
  Scenario: A deadline crossed between tool follow-ups refuses the next call
    Given a fake clock past CREW_DEADLINE, inside a task with tool follow-ups pending
    When the SDK loop makes its next model call
    Then the call is refused with the deadline stop, before any spend
  Scenario: NaN or infinite budgets are rejected at config load
    Given CREW_BUDGET_LIMIT_USD=nan (or inf)
    When the config loads
    Then validate() raises instead of starting a run
  Scenario: A naive or unparseable deadline is rejected at config load
    Given CREW_DEADLINE without a timezone (or unparseable)
    When the config loads
    Then validate() raises instead of crashing at the first stop check
  Scenario: Valid config still loads
    Given CREW_BUDGET_LIMIT_USD=200 and CREW_DEADLINE=2026-12-26T20:08:36Z
    When the config loads
    Then validate() passes
```

The deadline rides into the per-call spend guard the same way the
budget limit already does: `_init_spend` seeds the tracker from
config, and `_SpendMiddleware` consults the tracker before every
model call, tool follow-ups included. A tracker with no deadline
configured (bare `reset_spend()` in tests) checks spend only, so
the suite never depends on the calendar.
"""

import asyncio
from types import SimpleNamespace

import pytest

from conftest import require_crew

CLASSIC_ENDPOINT = "https://foundry-gpt-vaxvu3c2.openai.azure.com"


@pytest.fixture
def clients_mod():
    return require_crew("clients")


@pytest.fixture
def spend_mod():
    return require_crew("spend")


@pytest.fixture
def config_mod():
    return require_crew("config")


@pytest.fixture(autouse=True)
def clean_tracker(spend_mod):
    spend_mod.reset_spend()
    spend_mod.TRACKER.on_milestone = None
    yield
    spend_mod.reset_spend()
    spend_mod.TRACKER.on_milestone = None


def _middleware_call(clients_mod, calls):
    """Drive one non-streaming call through _SpendMiddleware."""
    middleware = clients_mod._SpendMiddleware()
    context = SimpleNamespace(
        stream=False,
        client=SimpleNamespace(model="gpt-5-4-mini"),
        result=SimpleNamespace(usage_details=None),
    )

    async def call_next():
        calls.append(1)

    asyncio.run(middleware.process(context, call_next))


def test_deadline_crossed_refuses_next_model_call(clients_mod, spend_mod):
    """Past CREW_DEADLINE with zero spend: the per-call guard refuses
    the next model call — a tool follow-up included — before any
    spend, naming the deadline stop."""
    spend_mod.reset_spend(deadline_iso="2020-01-01T00:00:00Z")
    calls: list = []
    with pytest.raises(spend_mod.SpendLimitExceeded, match="deadline"):
        _middleware_call(clients_mod, calls)
    assert calls == []
    assert spend_mod.spent_usd() == 0.0


def test_call_before_deadline_goes_through(clients_mod, spend_mod):
    """The same guard lets a call through while the deadline is
    still ahead — enforcement, not a blanket refusal."""
    spend_mod.reset_spend(deadline_iso="2099-01-01T00:00:00Z")
    calls: list = []
    _middleware_call(clients_mod, calls)
    assert calls == [1]


@pytest.mark.parametrize("invalid", ["nan", "inf", "-inf", "0", "-1"])
def test_invalid_budget_limit_rejected_at_load(config_mod, invalid):
    env = {"AZURE_OPENAI_ENDPOINT": CLASSIC_ENDPOINT,
           "CREW_BUDGET_LIMIT_USD": invalid}
    with pytest.raises(ValueError, match="CREW_BUDGET_LIMIT_USD"):
        config_mod.CrewConfig.from_env(env).validate()


@pytest.mark.parametrize("invalid", ["nan", "inf", "-inf", "-1"])
def test_invalid_budget_spent_rejected_at_load(config_mod, invalid):
    env = {"AZURE_OPENAI_ENDPOINT": CLASSIC_ENDPOINT,
           "CREW_BUDGET_SPENT_USD": invalid}
    with pytest.raises(ValueError, match="CREW_BUDGET_SPENT_USD"):
        config_mod.CrewConfig.from_env(env).validate()


@pytest.mark.parametrize("invalid", ["2026-12-26T20:08:36", "not-a-date", ""])
def test_invalid_deadline_rejected_at_load(config_mod, invalid):
    env = {"AZURE_OPENAI_ENDPOINT": CLASSIC_ENDPOINT,
           "CREW_DEADLINE": invalid}
    with pytest.raises(ValueError, match="CREW_DEADLINE"):
        config_mod.CrewConfig.from_env(env).validate()


def test_valid_stop_config_still_loads(config_mod):
    env = {
        "AZURE_OPENAI_ENDPOINT": CLASSIC_ENDPOINT,
        "CREW_BUDGET_LIMIT_USD": "200",
        "CREW_BUDGET_SPENT_USD": "0",
        "CREW_DEADLINE": "2026-12-26T20:08:36Z",
    }
    config_mod.CrewConfig.from_env(env).validate()  # must not raise
    # An explicit offset is a timezone too.
    env["CREW_DEADLINE"] = "2026-12-26T15:08:36-05:00"
    config_mod.CrewConfig.from_env(env).validate()  # must not raise
