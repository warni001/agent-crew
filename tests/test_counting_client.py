"""CountingChatClient: every non-streaming call is priced from
API-reported usage into the process spend tracker, and a spent
budget makes no further API calls at all.

Async calls run via asyncio.run (repo convention: no pytest-asyncio).

The raw SDK response hook is faked below the middleware; no
network is touched.
"""

from __future__ import annotations

import asyncio

import pytest
from agent_framework import ChatResponse, Message
from agent_framework_openai import RawOpenAIChatClient

from conftest import require_crew


@pytest.fixture
def clients_mod():
    return require_crew("clients")


@pytest.fixture
def spend_mod():
    return require_crew("spend")


@pytest.fixture
def roles_mod():
    return require_crew("roles")


@pytest.fixture(autouse=True)
def clean_tracker(spend_mod):
    spend_mod.reset_spend()
    spend_mod.TRACKER.on_milestone = None
    yield
    spend_mod.reset_spend()
    spend_mod.TRACKER.on_milestone = None


def _client(clients_mod, model="gpt-5-4-mini"):
    return clients_mod.CountingChatClient(model=model, api_key="<offline-test>")


def _run(client, messages):
    """Run one non-streaming call (asyncio.run: repo convention)."""
    return asyncio.run(client.get_response(messages))


def _response(model="gpt-5.4-mini", usage=None):
    return ChatResponse(
        messages=[Message(role="assistant", contents=["done"])],
        model=model,
        usage_details=usage,
    )


def test_call_records_usage(clients_mod, spend_mod, monkeypatch):
    client = _client(clients_mod)
    calls: list = []

    async def fake_get_response(self, messages, **kwargs):
        calls.append(kwargs)
        return _response(usage={"input_token_count": 1_000_000, "output_token_count": 100_000})

    monkeypatch.setattr(RawOpenAIChatClient, "_inner_get_response", fake_get_response)
    result = _run(client, [Message(role="user", contents=["hi"])])
    assert result.text == "done"
    assert calls  # exactly one SDK request made; the spend check below pins its cost
    # 1M mini input ($0.83) + 100k mini output ($0.495).
    assert spend_mod.spent_usd() == pytest.approx(1.325)


def test_unknown_deployment_is_rejected_before_sdk_request(clients_mod, spend_mod, monkeypatch):
    # The catalog fetch is faked ("not in the catalog") so the
    # rejection is offline and immediate — no network sweep.
    monkeypatch.setattr(spend_mod._prices, "fetch_deployment_rates", lambda key: None)

    async def unexpected(*args, **kwargs):
        pytest.fail("an unpriced deployment reached the SDK request hook")

    monkeypatch.setattr(RawOpenAIChatClient, "_inner_get_response", unexpected)
    with pytest.raises(ValueError, match="No price for deployment"):
        client = _client(clients_mod, model="unpriced")
        _run(client, [Message(role="user", contents=["hi"])])


@pytest.mark.parametrize("response_model", ["gpt-6.2-sol", None])
def test_configured_deployment_prices_the_call(clients_mod, spend_mod, monkeypatch, response_model):
    client = _client(clients_mod, model="gpt-5-4-mini")

    async def fake_get_response(self, messages, **kwargs):
        return _response(model=response_model, usage={"output_token_count": 1_000_000})

    monkeypatch.setattr(RawOpenAIChatClient, "_inner_get_response", fake_get_response)
    _run(client, [Message(role="user", contents=["hi"])])
    assert spend_mod.spent_usd() == pytest.approx(4.95)


def test_missing_usage_costs_zero(clients_mod, spend_mod, monkeypatch):
    client = _client(clients_mod)

    async def fake_get_response(self, messages, **kwargs):
        return _response(usage=None)

    monkeypatch.setattr(RawOpenAIChatClient, "_inner_get_response", fake_get_response)
    _run(client, [Message(role="user", contents=["hi"])])
    assert spend_mod.spent_usd() == pytest.approx(0.0)


def test_spent_budget_makes_no_api_call(clients_mod, spend_mod, monkeypatch):
    spend_mod.reset_spend(starting_usd=190.0)
    client = _client(clients_mod)
    calls: list = []

    async def fake_get_response(self, messages, **kwargs):
        calls.append(1)
        return _response(usage={"input_token_count": 1_000_000})

    monkeypatch.setattr(RawOpenAIChatClient, "_inner_get_response", fake_get_response)
    with pytest.raises(spend_mod.SpendLimitExceeded, match="stop line"):
        client.get_response([Message(role="user", contents=["hi"])])
    assert calls == []


def test_one_call_may_cross_the_line(clients_mod, spend_mod, monkeypatch):
    # $189.99 tracked: the next call goes through (checked before the
    # call), lands over $190, and only the call after it is refused.
    spend_mod.reset_spend(starting_usd=189.99)
    client = _client(clients_mod)

    async def fake_get_response(self, messages, **kwargs):
        return _response(usage={"input_token_count": 1_000_000})  # +$0.83

    monkeypatch.setattr(RawOpenAIChatClient, "_inner_get_response", fake_get_response)
    _run(client, [Message(role="user", contents=["hi"])])
    assert spend_mod.spent_usd() == pytest.approx(190.82)
    with pytest.raises(spend_mod.SpendLimitExceeded):
        client.get_response([Message(role="user", contents=["hi"])])


def test_streaming_passes_through_uncounted(clients_mod, spend_mod, monkeypatch):
    client = _client(clients_mod)
    from agent_framework_openai import OpenAIChatClient

    sentinel = object()

    def fake_get_response(self, messages, **kwargs):
        assert kwargs.get("stream") is True
        return sentinel

    monkeypatch.setattr(OpenAIChatClient, "get_response", fake_get_response)
    messages = [Message(role="user", contents=["hi"])]
    assert client.get_response(messages, stream=True) is sentinel
    assert spend_mod.spent_usd() == 0.0
    with spend_mod.task_limits(3, 59), pytest.raises(ValueError, match="streaming"):
        client.get_response(messages, stream=True)


def test_make_chat_client_builds_counting_client(clients_mod, roles_mod, monkeypatch):
    made: dict = {}

    class FakeCounting:
        def __init__(self, **kwargs):
            made.update(kwargs)

    monkeypatch.setattr(clients_mod, "CountingChatClient", FakeCounting)
    config_mod = require_crew("config")
    config = config_mod.CrewConfig(
        foundry_project_endpoint="https://foundry-gpt-vaxvu3c2.services.ai.azure.com/api/projects/crew"
    )
    roles_mod.make_chat_client(config, "gpt-5-4-mini")
    assert made["model"] == "gpt-5-4-mini"
    assert made["azure_endpoint"] == config.resolve_azure_openai_endpoint()
    assert made["api_version"] == "preview"
    assert "credential" in made


# --- per-role attribution (issue #293) ---------------------------------

def test_call_records_usage_under_its_role(clients_mod, spend_mod, monkeypatch):
    client = clients_mod.CountingChatClient(
        model="gpt-5-4-mini", api_key="<offline-test>", role="planner"
    )

    async def fake_get_response(self, messages, **kwargs):
        return _response(usage={"input_token_count": 1_000_000, "output_token_count": 100_000})

    monkeypatch.setattr(RawOpenAIChatClient, "_inner_get_response", fake_get_response)
    _run(client, [Message(role="user", contents=["hi"])])
    snap = spend_mod.TRACKER.snapshot()
    # 1M mini input ($0.83) + 100k mini output ($0.495).
    planner = snap["by_role"]["planner"]
    assert planner["input"] == 1_000_000
    assert planner["cached"] == 0
    assert planner["output"] == 100_000
    assert planner["usd"] == pytest.approx(1.325)
    assert snap["by_model"]["gpt-5-4-mini"]["input"] == 1_000_000
    assert "unknown" not in snap["by_role"]


def test_call_without_a_role_lands_in_unknown(clients_mod, spend_mod, monkeypatch):
    client = _client(clients_mod)

    async def fake_get_response(self, messages, **kwargs):
        return _response(usage={"input_token_count": 1_000_000})

    monkeypatch.setattr(RawOpenAIChatClient, "_inner_get_response", fake_get_response)
    _run(client, [Message(role="user", contents=["hi"])])
    snap = spend_mod.TRACKER.snapshot()
    assert set(snap["by_role"]) == {"unknown"}
    unknown = snap["by_role"]["unknown"]
    assert unknown["input"] == 1_000_000
    assert unknown["cached"] == 0
    assert unknown["output"] == 0
    assert unknown["usd"] == pytest.approx(0.83)


def test_make_chat_client_passes_role_through(clients_mod, roles_mod, monkeypatch):
    made: dict = {}

    class FakeCounting:
        def __init__(self, **kwargs):
            made.update(kwargs)

    monkeypatch.setattr(clients_mod, "CountingChatClient", FakeCounting)
    config_mod = require_crew("config")
    config = config_mod.CrewConfig(
        foundry_project_endpoint="https://foundry-gpt-vaxvu3c2.services.ai.azure.com/api/projects/crew"
    )
    roles_mod.make_chat_client(config, "gpt-5-4-mini", role="reviewer")
    assert made["role"] == "reviewer"
    assert made["model"] == "gpt-5-4-mini"
