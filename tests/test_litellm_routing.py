"""LiteLLM provider routing (issue #270, part 1).

`azure/<deployment>` stays on the classic Azure OpenAI client;
`azure_ai/<deployment>` goes through LiteLLM to the Foundry models
endpoint. The classic endpoint stays the default (a bare deployment
name means azure/). Spend is still priced from API-reported usage
against crew/model_prices.json — LiteLLM's cost registry is never
the source of truth.

The LiteLLM completion call is faked below the client; no network
is touched. The one live proof (a real deepseek-v4 call with a tool,
through an Agent) was run by hand during the PR and is recorded in
the PR body, not here.
"""

from __future__ import annotations

import asyncio
import os

import litellm
import pytest
from agent_framework import Message

from conftest import require_crew


@pytest.fixture
def clients_mod():
    return require_crew("clients")


@pytest.fixture
def config_mod():
    return require_crew("config")


@pytest.fixture
def roles_mod():
    return require_crew("roles")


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


# --- parse_provider_model ---


def test_parse_bare_name_means_azure(clients_mod):
    assert clients_mod.parse_provider_model("gpt-5-4-mini") == ("azure", "gpt-5-4-mini")


def test_parse_azure_prefix(clients_mod):
    assert clients_mod.parse_provider_model("azure/gpt-6-2-sol") == ("azure", "gpt-6-2-sol")


def test_parse_azure_ai_prefix(clients_mod):
    assert clients_mod.parse_provider_model("azure_ai/deepseek-v4") == ("azure_ai", "deepseek-v4")


def test_parse_rejects_unknown_provider(clients_mod):
    with pytest.raises(ValueError, match="unknown model provider"):
        clients_mod.parse_provider_model("foo/bar")


def test_parse_rejects_empty_deployment(clients_mod):
    with pytest.raises(ValueError, match="names no deployment"):
        clients_mod.parse_provider_model("azure/")


@pytest.mark.parametrize("bad", ["", None])
def test_parse_rejects_empty_model(clients_mod, bad):
    with pytest.raises(ValueError, match="model must be a non-empty string"):
        clients_mod.parse_provider_model(bad)


# --- build_chat_client dispatch ---


def test_build_chat_client_bare_model_is_classic(clients_mod, monkeypatch):
    made: dict = {}

    class FakeCounting:
        def __init__(self, **kwargs):
            made.update(kwargs)

    monkeypatch.setattr(clients_mod, "CountingChatClient", FakeCounting)
    clients_mod.build_chat_client("https://x.openai.azure.com", "gpt-5-4-mini")
    assert made["model"] == "gpt-5-4-mini"
    assert made["azure_endpoint"] == "https://x.openai.azure.com"
    assert made["api_version"] == "preview"


def test_build_chat_client_azure_ai_requires_key(clients_mod):
    with pytest.raises(ValueError, match="AZURE_AI_API_KEY"):
        clients_mod.build_chat_client(
            "https://x.openai.azure.com",
            "azure_ai/deepseek-v4",
            litellm_api_base="https://x.services.ai.azure.com/models",
        )


def test_build_chat_client_azure_ai_requires_endpoint(clients_mod):
    with pytest.raises(ValueError, match="AZURE_AI_API_BASE"):
        clients_mod.build_chat_client(
            "https://evil.example/", "azure_ai/deepseek-v4", litellm_api_key="k"
        )


def test_build_chat_client_unknown_provider(clients_mod):
    with pytest.raises(ValueError, match="unknown model provider"):
        clients_mod.build_chat_client("https://x.openai.azure.com", "foo/bar")


def test_build_chat_client_azure_ai_makes_litellm_client(clients_mod):
    client = clients_mod.build_chat_client(
        "https://foundry-gpt-wi3vr36i.openai.azure.com",
        "azure_ai/deepseek-v4",
        litellm_api_base="https://foundry-gpt-wi3vr36i.services.ai.azure.com/models",
        litellm_api_key="k",
    )
    assert isinstance(client, clients_mod.LiteLLMChatClient)
    assert client.model == "deepseek-v4"


# --- make_chat_client dispatch (roles.py) ---


def test_make_chat_client_dispatches_azure_ai(roles_mod, config_mod):
    config = config_mod.CrewConfig(
        foundry_project_endpoint="https://foundry-gpt-vaxvu3c2.services.ai.azure.com/api/projects/crew",
        azure_ai_api_key="k",
    )
    client = roles_mod.make_chat_client(config, "azure_ai/deepseek-v4")
    assert client.model == "deepseek-v4"
    assert client.__class__.__name__ == "LiteLLMChatClient"


# --- LiteLLM client: fake completion, real pricing ---


def _fake_response(content="hello", usage=None, tool_calls=None):
    message = {"role": "assistant", "content": content, "tool_calls": tool_calls}
    return litellm.ModelResponse(
        id="chatcmpl-test",
        created=1796454452,
        model="deepseek-v4",
        object="chat.completion",
        choices=[{"index": 0, "message": message, "finish_reason": "stop"}],
        usage=usage or {"prompt_tokens": 10, "completion_tokens": 4, "total_tokens": 14},
    )


def _litellm_client(clients_mod, completion_fn, model="deepseek-v4"):
    return clients_mod.LiteLLMChatClient(
        litellm_model="azure_ai/" + model,
        litellm_api_base="https://foundry-gpt-wi3vr36i.services.ai.azure.com/models",
        litellm_api_key="k",
        model=model,
        completion_fn=completion_fn,
    )


def test_litellm_call_prices_from_table(clients_mod, spend_mod):
    seen: dict = {}

    async def fake_completion(**kwargs):
        seen.update(kwargs)
        return _fake_response()

    client = _litellm_client(clients_mod, fake_completion)
    result = asyncio.run(client.get_response([Message(role="user", contents=["hi"])]))
    assert result.text == "hello"
    assert result.model == "deepseek-v4"
    assert result.usage_details == {
        "input_token_count": 10,
        "output_token_count": 4,
        "total_token_count": 14,
    }
    # 10 in ($1.925) + 4 out ($3.828) per 1M.
    assert spend_mod.spent_usd() == pytest.approx(10 * 1.925 / 1e6 + 4 * 3.828 / 1e6)
    # The LiteLLM model string goes to LiteLLM; the deployment name is
    # what pricing sees.
    assert seen["model"] == "azure_ai/deepseek-v4"


def test_litellm_call_parses_tool_call(clients_mod):
    async def fake_completion(**kwargs):
        return _fake_response(
            content=None,
            tool_calls=[
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "get_magic_number", "arguments": "{}"},
                }
            ],
        )

    client = _litellm_client(clients_mod, fake_completion)
    result = asyncio.run(client.get_response([Message(role="user", contents=["hi"])]))
    calls = [
        c
        for m in result.messages
        for c in m.contents
        if getattr(c, "type", None) == "function_call"
    ]
    assert len(calls) == 1
    assert calls[0].name == "get_magic_number"
    assert calls[0].arguments == "{}"
    assert calls[0].call_id == "call_1"


def test_litellm_call_drops_auto_tool_choice(clients_mod):
    """azure_ai rejects tool_choice; "auto" is its default, so the
    client drops exactly that value before calling LiteLLM."""
    seen: dict = {}

    async def fake_completion(**kwargs):
        seen.update(kwargs)
        return _fake_response()

    client = _litellm_client(clients_mod, fake_completion)
    asyncio.run(
        client.get_response(
            [Message(role="user", contents=["hi"])],
            options={"tools": [], "tool_choice": "auto"},
        )
    )
    assert "tool_choice" not in seen


def test_litellm_unpriced_deployment_rejected_before_call(clients_mod, spend_mod, monkeypatch):
    # The catalog fetch is faked ("not in the catalog") so the
    # rejection is offline and immediate — no network sweep.
    monkeypatch.setattr(spend_mod._prices, "fetch_deployment_rates", lambda key: None)
    called: list = []

    async def fake_completion(**kwargs):
        called.append(1)
        return _fake_response()

    client = _litellm_client(clients_mod, fake_completion, model="deepseek-v9")
    with pytest.raises(ValueError, match="No price for deployment"):
        asyncio.run(client.get_response([Message(role="user", contents=["hi"])]))
    assert called == []


def test_litellm_streaming_refused(clients_mod):
    client = _litellm_client(clients_mod, lambda **kw: None)
    # Eager refusal: the ValueError fires at call time, before any
    # stream object is handed back.
    with pytest.raises(ValueError, match="streaming is not supported"):
        client.get_response([Message(role="user", contents=["hi"])], stream=True)


# --- NO_PROXY sanitizer (VM quirk) ---


def test_sanitize_no_proxy_replaces_ipv6_literals(clients_mod, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "[::1],fd8b::1,example.com")
    monkeypatch.setenv("no_proxy", "localhost")
    clients_mod._sanitize_no_proxy()
    assert os.environ["NO_PROXY"] == "localhost,127.0.0.1"
    assert os.environ["no_proxy"] == "localhost"


def test_sanitize_no_proxy_leaves_clean_values(clients_mod, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "localhost,127.0.0.1")
    monkeypatch.setenv("no_proxy", "example.com")
    clients_mod._sanitize_no_proxy()
    assert os.environ["NO_PROXY"] == "localhost,127.0.0.1"
    assert os.environ["no_proxy"] == "example.com"


# --- models endpoint derivation (config.py) ---


MODELS_ENDPOINT = "https://foundry-gpt-vaxvu3c2.services.ai.azure.com/models"


def test_derive_models_from_project_endpoint(config_mod):
    from tests.test_config import PROJECT_ENDPOINT

    assert config_mod.derive_models_endpoint(PROJECT_ENDPOINT) == MODELS_ENDPOINT


def test_derive_models_from_account_endpoint(config_mod):
    from tests.test_config import ACCOUNT_ENDPOINT

    assert config_mod.derive_models_endpoint(ACCOUNT_ENDPOINT) == MODELS_ENDPOINT


def test_derive_models_from_classic_endpoint(config_mod):
    from tests.test_config import CLASSIC_ENDPOINT

    assert config_mod.derive_models_endpoint(CLASSIC_ENDPOINT) == MODELS_ENDPOINT


def test_derive_models_passes_models_url_through(config_mod):
    assert config_mod.derive_models_endpoint(MODELS_ENDPOINT) == MODELS_ENDPOINT


def test_derive_models_rejects_garbage(config_mod):
    assert config_mod.derive_models_endpoint("https://evil.example/") == ""
    assert config_mod.derive_models_endpoint("") == ""
    assert config_mod.derive_models_endpoint("not a url") == ""


def test_resolve_models_explicit_base_wins(config_mod):
    from tests.test_config import PROJECT_ENDPOINT

    cfg = config_mod.CrewConfig(
        foundry_project_endpoint=PROJECT_ENDPOINT,
        azure_ai_api_base="https://other.services.ai.azure.com/models",
    )
    assert (
        cfg.resolve_models_endpoint()
        == "https://other.services.ai.azure.com/models"
    )


def test_resolve_models_derives_when_no_explicit_base(config_mod):
    from tests.test_config import PROJECT_ENDPOINT

    cfg = config_mod.CrewConfig(foundry_project_endpoint=PROJECT_ENDPOINT)
    assert cfg.resolve_models_endpoint() == MODELS_ENDPOINT


def test_from_env_reads_azure_ai_api_key(config_mod, monkeypatch):
    monkeypatch.setenv("AZURE_AI_API_KEY", "k-test")
    cfg = config_mod.CrewConfig.from_env()
    assert cfg.azure_ai_api_key == "k-test"
