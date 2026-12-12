"""Chat client construction. Factory-injectable so tests never touch
the network.

Provider routing (LiteLLM, issue #270). A configured model is
``<provider>/<deployment>``; a bare deployment name means the classic
Azure OpenAI endpoint (provider ``azure``) — the default, unchanged.
Provider ``azure_ai`` routes through LiteLLM to the Foundry inference
endpoint (``*.services.ai.azure.com/models``), proven Dec 4, 2026
against deepseek-v4. The classic endpoint stays the default until the
new route is proven on a task; switching deployments is a config
change (CREW_MODEL_*), not a code change.

Why a LiteLLM client instead of pointing the framework's OpenAI
client at the models endpoint: the framework's OpenAIChatClient uses
the Responses API, and the Foundry inference endpoint 404s it
(verified live Dec 5, 2026) — only Chat Completions is served there.
So the azure_ai/ path subclasses the framework's Chat Completions
client (OpenAIChatCompletionClient, same middleware + tool-loop layers
as the classic client) and swaps only the completion call for
litellm.acompletion, reusing the framework's request preparation and
response parsing (including tool calls). Spend tracking stays on top:
the _SpendMiddleware prices every call from API-reported usage via
model_prices.json; LiteLLM's cost registry is never consulted.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from agent_framework import ChatMiddleware, Message
from agent_framework.exceptions import ChatClientException
from agent_framework_openai import OpenAIChatClient, OpenAIChatCompletionClient
from openai.types.chat import ChatCompletion

from .config import derive_models_endpoint
from .spend import (
    TRACKER,
    SpendLimitExceeded,
    check_task_cost,
    deployment_prices,
    record_usage,
    remaining_task_seconds,
)

# The exact combination the Nov 19 live probes proved: the classic
# endpoint with api_version "preview". OpenAIChatClient's Azure
# routing always builds the /openai/v1 base URL, and Azure only
# accepts api-version=preview there — the dated 2025-04-01-preview
# 400s ("API version not supported"). That dated version only works
# on the legacy /openai path, which the framework never uses.
# "preview" is also the SDK default
# (DEFAULT_AZURE_OPENAI_RESPONSES_API_VERSION), but pass it
# explicitly so the version is pinned, not inherited — do not drop it.
AZURE_OPENAI_API_VERSION = "preview"


def parse_provider_model(model: str | None) -> tuple[str, str]:
    """Split a configured model into (provider, deployment).

    ``azure_ai/deepseek-v4`` -> ("azure_ai", "deepseek-v4");
    ``azure/gpt-6-2-sol`` -> ("azure", "gpt-6-2-sol"); a bare deployment
    name means the classic endpoint, provider "azure". Anything else
    with a "/" is an unknown provider and fails loudly — a typo in a
    CREW_MODEL_* value must never silently route somewhere unintended.
    """
    if not model or not isinstance(model, str):
        raise ValueError(f"model must be a non-empty string, got {model!r}")
    if "/" not in model:
        return "azure", model
    provider, deployment = model.split("/", 1)
    if provider not in ("azure", "azure_ai"):
        raise ValueError(
            f"unknown model provider {provider!r} in {model!r}; "
            "expected 'azure/<deployment>' or 'azure_ai/<deployment>'"
        )
    if not deployment:
        raise ValueError(f"model {model!r} names no deployment")
    return provider, deployment


def _to_chat_completion(raw: Any) -> ChatCompletion:
    """Normalize a LiteLLM reply to a real OpenAI ChatCompletion.

    LiteLLM's ModelResponse quacks like a ChatCompletion but is not
    one: the framework's parser does isinstance checks against the
    OpenAI SDK's Choice (a LiteLLM Choices object takes the streaming
    branch and breaks on ``.delta``). Validating the dumped dict
    through the OpenAI type gives the parser exactly what it expects
    — same text, tool calls, and usage, now as real SDK objects.
    """
    if isinstance(raw, ChatCompletion):
        return raw
    if hasattr(raw, "model_dump"):
        return ChatCompletion.model_validate(raw.model_dump())
    if isinstance(raw, dict):
        return ChatCompletion.model_validate(raw)
    raise TypeError(f"LiteLLM reply is not a ChatCompletion: {type(raw).__name__}")


def _sanitize_no_proxy() -> None:
    """Replace NO_PROXY values httpx cannot parse (VM quirk, Dec 4).

    The VM's NO_PROXY/no_proxy contains IPv6 literals (``::1``,
    ``[::1]``, ``fd8b:...``) that httpx rejects with InvalidURL, which
    breaks every LiteLLM call. ``localhost,127.0.0.1`` keeps local
    traffic direct and leaves everything else on the proxy. Only
    values containing an IPv6 literal (``[`` or ``::``) are replaced;
    anything else is left alone. The container (no such entries) is
    unaffected.
    """
    for var in ("NO_PROXY", "no_proxy"):
        value = os.environ.get(var, "")
        if "[" in value or "::" in value:
            os.environ[var] = "localhost,127.0.0.1"


def _check_global_spend() -> None:
    # The per-call guard: spend line and hard deadline, checked
    # before every model call including tool follow-ups, so a run
    # that starts before the deadline cannot spend past it between
    # boundary checks (issue #492).
    if reason := TRACKER.stop_reason():
        raise SpendLimitExceeded(f"{reason}; refusing another model call")


class _SpendMiddleware(ChatMiddleware):
    """The SDK invokes chat middleware inside its tool-call loop.

    ``role`` is the name of the role that owns this client
    (planner, builder, reviewer, merger, stall_diagnosis,
    failure_audit); every response this client makes is attributed
    to it in the spend tracker (issue #293), so a role's cost is
    measurable before and after a model switch. None means the
    client was built without a role — the tracker attributes those
    calls to "unknown" instead of dropping them.
    """

    def __init__(self, role: str | None = None) -> None:
        super().__init__()
        self._role = role

    async def process(self, context, call_next):
        if context.stream:
            await call_next()
            return
        remaining_task_seconds()
        check_task_cost()
        _check_global_spend()
        deployment = context.client.model
        deployment_prices(deployment)
        await call_next()
        record_usage(deployment, getattr(context.result, "usage_details", None), role=self._role)
        # Stop before the SDK executes any tools requested by this response.
        check_task_cost()
        remaining_task_seconds()


class CountingChatClient(OpenAIChatClient):
    """Price each non-streaming model response, including tool follow-ups.

    ``role`` names the role that owns this client; it is passed to
    _SpendMiddleware so the response is attributed to that role
    (issue #293). None leaves the calls unattributed ("unknown").
    """

    def __init__(self, *args: Any, middleware=None, role: str | None = None, **kwargs: Any) -> None:
        super().__init__(
            *args, middleware=[_SpendMiddleware(role=role), *(middleware or ())], **kwargs
        )
        # include_detailed_errors=True: the framework default is False,
        # so a failed tool call reaches the model as the opaque "Error:
        # Function failed." — the Nov 20 #9 run stalled with two
        # shell tool RuntimeErrors nobody could see. The error text
        # comes from the crew's own tools (command + output, capped);
        # no secret ever flows through a tool result, so the
        # framework's sensitive-information caveat does not apply
        # here. The model seeing the real error is also what lets it
        # self-correct instead of guessing.
        self.function_invocation_configuration["include_detailed_errors"] = True

    def get_response(
        self,
        messages: Sequence[Message],
        *,
        stream: bool = False,
        options: Any = None,
        **kwargs: Any,
    ):
        if stream:
            # Never let streaming (unused by the crew) bypass task accounting.
            if remaining_task_seconds() is not None:
                raise ValueError("streaming is not supported under task limits")
        else:
            _check_global_spend()
        return super().get_response(messages, stream=stream, options=options, **kwargs)


class LiteLLMChatClient(OpenAIChatCompletionClient):
    """Chat client for the Foundry inference endpoint via LiteLLM.

    Subclasses the framework's Chat Completions client, so the
    middleware (including _SpendMiddleware) and the tool-call loop
    run exactly as they do on the classic path. Only the completion
    call is swapped: instead of the OpenAI SDK it calls
    litellm.acompletion with the prepared request options, and the
    reply is normalized to a real OpenAI ChatCompletion
    (_to_chat_completion: LiteLLM's ModelResponse quacks like one
    but is not one, and the framework's parser isinstance-checks
    Choice) before the framework's own _parse_response_from_openai
    converts it — text, tool calls, and usage parse the same way.

    ``model`` is the deployment name (e.g. "deepseek-v4") — the
    _SpendMiddleware prices by it via model_prices.json, so a
    deployment with no price row fails loudly before the call, same
    as the classic path. The LiteLLM model string
    ("azure_ai/deepseek-v4") is only ever passed to LiteLLM itself.
    Streaming is refused outright: the crew never streams, and
    CountingChatClient refuses it under task limits too.
    """

    def __init__(
        self,
        *,
        litellm_model: str,
        litellm_api_base: str,
        litellm_api_key: str,
        model: str,
        middleware=None,
        completion_fn=None,
        role: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            model=model,
            api_key=litellm_api_key,
            base_url=litellm_api_base,
            middleware=[_SpendMiddleware(role=role), *(middleware or ())],
            **kwargs,
        )
        # Same rationale as CountingChatClient: the model must see the
        # real tool error to self-correct instead of guessing.
        self.function_invocation_configuration["include_detailed_errors"] = True
        self._litellm_model = litellm_model
        self._litellm_api_base = litellm_api_base
        self._litellm_api_key = litellm_api_key
        # Injectable for offline tests (no network, no litellm import).
        self._completion_fn = completion_fn

    def _resolve_completion_fn(self):
        if self._completion_fn is not None:
            return self._completion_fn
        # Lazy import: the classic path never pays the litellm import.
        import litellm

        self._completion_fn = litellm.acompletion
        return self._completion_fn

    def get_response(
        self,
        messages: Sequence[Message],
        *,
        stream: bool = False,
        options: Any = None,
        compaction_strategy: Any = None,
        tokenizer: Any = None,
        function_invocation_kwargs: Any = None,
        client_kwargs: Any = None,
    ):
        # Eager refusal: _inner_get_response is an async def, so a
        # stream=True call would otherwise reach the framework's
        # streaming path as a bare coroutine and fail with an
        # AttributeError instead of a readable error. The crew never
        # streams, so refusing here is the whole contract.
        if stream:
            raise ValueError("streaming is not supported by the LiteLLM client")
        return super().get_response(
            messages,
            stream=False,
            options=options,
            compaction_strategy=compaction_strategy,
            tokenizer=tokenizer,
            function_invocation_kwargs=function_invocation_kwargs,
            client_kwargs=client_kwargs,
        )

    async def _inner_get_response(
        self,
        *,
        messages: Sequence[Message],
        options: Any,
        stream: bool = False,
        **kwargs: Any,
    ):
        if stream:
            raise ValueError("streaming is not supported by the LiteLLM client")
        # Reuse the framework's request preparation (messages, tools,
        # model default) and response parsing; only the transport is
        # LiteLLM. request_options is already in OpenAI Chat Completions
        # shape, which litellm.acompletion accepts as-is.
        options_dict = self._prepare_options(messages, options)
        request_options = dict(options_dict)
        extra_headers = kwargs.get("extra_headers")
        if extra_headers is not None:
            request_options["extra_headers"] = dict(extra_headers)
        request_options["model"] = self._litellm_model
        # azure_ai rejects tool_choice (LiteLLM UnsupportedParamsError)
        # but "auto" is the provider default — the model may call tools
        # or answer directly either way — so dropping exactly "auto"
        # changes nothing. Any other tool_choice is left in place so
        # LiteLLM fails loudly instead of silently changing behaviour.
        if request_options.get("tool_choice") == "auto":
            del request_options["tool_choice"]
        _sanitize_no_proxy()
        try:
            raw = await self._resolve_completion_fn()(
                api_base=self._litellm_api_base,
                api_key=self._litellm_api_key,
                stream=False,
                **request_options,
            )
        except Exception as ex:
            raise ChatClientException(
                f"LiteLLM client failed to complete the prompt: {ex}",
                inner_exception=ex,
            ) from ex
        return self._parse_response_from_openai(_to_chat_completion(raw), options)


def _default_factory(endpoint, model, api_version=AZURE_OPENAI_API_VERSION, role=None, **kwargs):
    from azure.identity import DefaultAzureCredential

    return CountingChatClient(
        model=model,
        azure_endpoint=endpoint,
        credential=DefaultAzureCredential(),
        api_version=api_version,
        role=role,
        **kwargs,
    )


def build_smoke_client(endpoint, model, api_version=AZURE_OPENAI_API_VERSION):
    """A plain OpenAIChatClient for the deploy smoke call: one attempt, retries off.

    The framework exposes no retries knob — the only way to turn
    retries off is to hand it a pre-built AsyncAzureOpenAI with
    max_retries=0. That replicates the framework's Azure wiring
    (endpoint + Entra token provider) for one call, so it lives here
    next to the factory it parallels, not in __main__. It is NOT a
    CountingChatClient: the smoke call is deploy overhead, not crew
    work, and must not touch spend tracking.

    The client points at ``<endpoint>/openai/v1/``, not at the
    classic ``azure_endpoint``. The framework's Responses-mode wiring
    does the same (``load_openai_service_settings`` sets
    ``base_url`` to ``<endpoint>/openai/v1/`` when it builds the
    client itself). The classic endpoint makes Responses calls hit
    ``<endpoint>/openai/responses``, which 404s for the
    ``gpt-6-2-sol`` deployment — that 404 failed every deploy's
    rollback-watch smoke (Dec 2, 2026). The ``/openai/v1`` surface
    is the one that serves Responses for this deployment.
    """
    from azure.identity import DefaultAzureCredential
    from openai import AsyncAzureOpenAI

    credential = DefaultAzureCredential()
    client = AsyncAzureOpenAI(
        base_url=f"{endpoint.rstrip('/')}/openai/v1/",
        api_version=api_version,
        azure_ad_token_provider=lambda: credential.get_token(
            "https://cognitiveservices.azure.com/.default"
        ).token,
        max_retries=0,
    )
    return OpenAIChatClient(model=model, async_client=client)


def _litellm_factory(endpoint, deployment, *, litellm_api_base, litellm_api_key, litellm_completion_fn=None, role=None):
    """LiteLLM client for one azure_ai/ deployment.

    The models endpoint comes from the caller (config) when given,
    else is derived from the classic endpoint — both name the same
    Foundry account. A missing API key fails here, before any model
    call, naming the env var to set. ``role`` names the role that
    owns the client, for per-role spend attribution (issue #293).
    """
    api_base = litellm_api_base or derive_models_endpoint(endpoint)
    if not api_base:
        raise ValueError(
            "no Foundry inference endpoint for azure_ai/ models: set "
            "AZURE_AI_API_BASE, or FOUNDRY_PROJECT_ENDPOINT as a Foundry "
            "project or account endpoint"
        )
    if not litellm_api_key:
        raise ValueError(
            "azure_ai/ models need an API key: set AZURE_AI_API_KEY "
            "(the Foundry account key; the classic endpoint uses Entra "
            "ID instead, so it needs no key)"
        )
    return LiteLLMChatClient(
        litellm_model=f"azure_ai/{deployment}",
        litellm_api_base=api_base,
        litellm_api_key=litellm_api_key,
        model=deployment,
        completion_fn=litellm_completion_fn,
        role=role,
    )


def build_chat_client(
    endpoint,
    model,
    api_version=AZURE_OPENAI_API_VERSION,
    client_factory=None,
    *,
    litellm_api_base=None,
    litellm_api_key=None,
    litellm_completion_fn=None,
    role=None,
):
    """Build a chat client for ``endpoint`` + ``model``.

    The model string carries the provider: a bare deployment name (or
    ``azure/<deployment>``) builds the classic CountingChatClient on
    the Azure OpenAI endpoint (the default, unchanged);
    ``azure_ai/<deployment>`` builds a LiteLLMChatClient on the Foundry
    inference endpoint. ``client_factory`` injects the classic-path
    factory in tests; ``litellm_completion_fn`` injects the LiteLLM
    completion call in tests. An unknown provider fails loudly.
    ``role`` names the role that owns the client, for per-role spend
    attribution (issue #293); None leaves its calls unattributed.
    """
    provider, deployment = parse_provider_model(model)
    if provider == "azure_ai":
        return _litellm_factory(
            endpoint,
            deployment,
            litellm_api_base=litellm_api_base,
            litellm_api_key=litellm_api_key,
            litellm_completion_fn=litellm_completion_fn,
            role=role,
        )
    factory = client_factory or _default_factory
    return factory(endpoint, deployment, api_version=api_version, role=role)


__all__ = [
    "AZURE_OPENAI_API_VERSION",
    "CountingChatClient",
    "LiteLLMChatClient",
    "build_chat_client",
    "build_smoke_client",
    "parse_provider_model",
]
