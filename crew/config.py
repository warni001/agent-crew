"""Config for the crew. Env only — no secrets, model IDs, or environment
values hardcoded here beyond env-overridable defaults.

Secrets: GITHUB_TOKEN is set at runtime from Key Vault (never in code,
files, or logs). Never edit a .env file directly — hand the exact line
to the operator instead.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from urllib.parse import urlparse

from .credit import parse_deadline

ALLOWED_REPO = "warni001/agent-crew"


class ConfigError(ValueError):
    """Raised when required config is missing or empty."""


# Responses API reasoning-effort ladder (OpenAIChatOptions.reasoning).
# Shared by config validation and the roles that pass it through.
REASONING_EFFORTS = frozenset({"none", "low", "medium", "high", "xhigh", "max"})

# Chat calls go to the classic Azure OpenAI endpoint
# (https://<account>.openai.azure.com), NOT the Foundry project
# endpoint — proven live Nov 19: the project endpoint returns HTTP
# 200 with zero usage and no message output even for "Say hello",
# while the classic endpoint returns real text and the ledger prompt
# returns valid JSON with no format forcing. OpenAIChatClient
# (agent-framework-openai 1.18.2) takes the classic endpoint as
# azure_endpoint with api_version "preview" (see
# crew/clients.py). FOUNDRY_PROJECT_ENDPOINT is still set by bicep;
# the classic endpoint is derived from it when AZURE_OPENAI_ENDPOINT
# is unset, so no bicep change is needed.
_CLASSIC_ENDPOINT_SUFFIX = ".openai.azure.com"
# Foundry inference (serverless) endpoint path: the OpenAI-compatible
# Chat Completions surface for deployed Foundry models. LiteLLM's
# azure_ai/ provider talks to it (proven Dec 4, 2026 against
# deepseek-v4). The classic endpoint does NOT serve this path.
_MODELS_ENDPOINT_SUFFIX = ".services.ai.azure.com"
_MODELS_ENDPOINT_PATH = "/models"


def derive_models_endpoint(value: str) -> str:
    """Foundry inference endpoint for a Foundry account value.

    ``https://<account>.services.ai.azure.com/api/projects/<project>``,
    ``https://<account>.cognitiveservices.azure.com/``, and the classic
    ``https://<account>.openai.azure.com`` all name the same account,
    whose inference endpoint is ``https://<account>.services.ai.azure.com/models``.
    An inference endpoint passes through unchanged. Anything else
    returns "" (not derivable). Mirrors derive_classic_endpoint.
    """
    raw = (value or "").rstrip("/")
    host = urlparse(raw).hostname or ""
    if host.endswith(_MODELS_ENDPOINT_SUFFIX) and raw.endswith(_MODELS_ENDPOINT_PATH):
        return raw
    for suffix in (_MODELS_ENDPOINT_SUFFIX, ".cognitiveservices.azure.com", _CLASSIC_ENDPOINT_SUFFIX):
        if host.endswith(suffix):
            return f"https://{host[: -len(suffix)]}{_MODELS_ENDPOINT_SUFFIX}{_MODELS_ENDPOINT_PATH}"
    return ""


def derive_classic_endpoint(value: str) -> str:
    """Classic Azure OpenAI endpoint for a Foundry account value.

    ``https://<account>.services.ai.azure.com/api/projects/<project>``
    and ``https://<account>.cognitiveservices.azure.com/`` both name
    the same account, whose classic endpoint is
    ``https://<account>.openai.azure.com``. A classic endpoint passes
    through unchanged. Anything else returns "" (not derivable).
    """
    host = urlparse(value or "").hostname or ""
    for suffix in (".services.ai.azure.com", ".cognitiveservices.azure.com"):
        if host.endswith(suffix):
            return f"https://{host[: -len(suffix)]}{_CLASSIC_ENDPOINT_SUFFIX}"
    if host.endswith(_CLASSIC_ENDPOINT_SUFFIX):
        return f"https://{host}"
    return ""


@dataclass(frozen=True)
class CrewConfig:
    """Everything the crew needs, read from the environment."""

    repo: str = ALLOWED_REPO
    foundry_project_endpoint: str = ""
    # Explicit classic endpoint override (env AZURE_OPENAI_ENDPOINT).
    # Empty means "derive it from foundry_project_endpoint".
    azure_openai_endpoint: str = ""
    key_vault_url: str = ""
    github_token: str = ""  # From Key Vault at runtime; never logged.
    planner_model: str = "gpt-6-2-sol"  # Deployment name, not model name.
    reviewer_model: str = "gpt-6-2-sol"
    # The audit turn's model (env CREW_MODEL_AUDITOR). Empty means
    # "follow the reviewer": the auditor is rarely called, so it
    # rides the reviewer's model unless told otherwise.
    auditor_model: str = "gpt-6-2-sol"
    # Reasoning effort for the reviewer (env CREW_MODEL_REVIEWER_EFFORT)
    # and the auditor (env CREW_MODEL_AUDITOR_EFFORT, else the
    # reviewer's). None means "no reasoning option" — the framework
    # default. Values are the Responses API effort ladder. The
    # planner, builder, and merger take the same option from their
    # own env vars (CREW_MODEL_PLANNER_EFFORT,
    # CREW_MODEL_BUILDER_EFFORT, CREW_MODEL_MERGER_EFFORT); unset
    # means the framework default, as before.
    reviewer_effort: str | None = None
    auditor_effort: str | None = None
    planner_effort: str | None = None
    builder_effort: str | None = None
    merger_effort: str | None = None
    builder_model: str = "gpt-6-2-sol"
    merger_model: str = "gpt-6-2-sol"
    manager_model: str = "gpt-6-2-sol"  # Unused under sequential
    # orchestration (there is no manager agent); retained so the env
    # knob stays valid if a coordinating agent is added back.
    budget_limit_usd: float = 200.0
    max_tasks_per_poll: int = 1
    task_cost_limit_usd: float = 3.0
    task_time_limit_minutes: float = 59.0
    # Manual starting offset: spend incurred before the tracker existed.
    # It only seeds the tracker at process start (crew/spend.py); the
    # live total is what the tracker counts from API-reported usage.
    budget_spent_usd: float = 0.0
    # Hard deadline: Sat Dec 26 3:08:36pm ET == 20:08:36 UTC.
    deadline_iso: str = "2026-12-26T20:08:36Z"
    ledger_path: str = "crew-ledger.jsonl"
    # Full Table URL; mandatory in Container Apps.
    ledger_table_url: str = ""
    # Foundry inference (azure_ai/) API key (env AZURE_AI_API_KEY).
    # Only the LiteLLM route needs it: the classic endpoint authenticates
    # with Entra ID (DefaultAzureCredential), not a key. Empty means
    # "no azure_ai/ route" — requesting one fails loudly at client build.
    azure_ai_api_key: str = ""
    # Explicit Foundry inference endpoint override (env AZURE_AI_API_BASE).
    # Empty means "derive it from foundry_project_endpoint".
    azure_ai_api_base: str = ""
    # GitHub webhook HMAC secret (env CREW_WEBHOOK_SECRET). Set at
    # runtime from the vault, like GITHUB_TOKEN; the receiver refuses
    # every delivery without it. Only the receiver mode needs it.
    webhook_secret: str = ""
    # Container Apps Job the receiver starts per admitted delivery
    # (env CREW_JOB_NAME). The bicep names the Job this; override
    # only if the Job was renamed there.
    job_name: str = "ca-agent-crew-job"
    sandbox_job_name: str = ""
    sandbox_mailbox_url: str = ""
    github_app_id: str = ""
    github_app_installation_id: str = ""
    # Azure placement of that Job (env CREW_AZURE_SUBSCRIPTION_ID,
    # CREW_AZURE_RESOURCE_GROUP). Bicep sets both from its own
    # subscription() and resourceGroup(); the Job runner needs them
    # to build the ARM start URL. Only the receiver and batch modes
    # need them.
    azure_subscription_id: str = ""
    azure_resource_group: str = ""
    # Port the receiver listens on (env CREW_RECEIVER_PORT). Bicep
    # sets ingress targetPort 8080, so 8080 is the default. 80 is
    # a privileged port: the container runs as non-root appuser and
    # cannot bind it (PermissionError on startup, crash loop).
    receiver_port: int = 8080
    # Round cap for one Magentic run. Unused under sequential
    # orchestration (there are no rounds, only one pass per agent);
    # retained so CREW_MAX_ROUNDS stays a valid knob if a loop-back
    # is added later. The framework default is None (unlimited); the
    # cap existed for stall detection plus bounded burn: a stuck task
    # must stop and be re-queued by a human instead of burning the
    # whole budget. 10 was an arbitrary scaffold default and too
    # small: the first self-build hit it and terminated with zero PRs.
    # 30 fits real tasks; the credit guard and deadline still apply.
    max_rounds: int = 30

    @property
    def foundry_gpt_endpoint(self) -> str:
        """Alias for foundry_project_endpoint (the env var name)."""
        return self.foundry_project_endpoint

    def resolve_azure_openai_endpoint(self) -> str:
        """Classic endpoint for chat calls: the explicit
        AZURE_OPENAI_ENDPOINT wins, else derive it from the Foundry
        project/account endpoint. "" means nothing usable was set."""
        if self.azure_openai_endpoint:
            return self.azure_openai_endpoint.rstrip("/")
        return derive_classic_endpoint(self.foundry_project_endpoint)

    def resolve_models_endpoint(self) -> str:
        """Foundry inference endpoint for azure_ai/ chat calls: the
        explicit AZURE_AI_API_BASE wins, else derive it from the Foundry
        project/account endpoint. "" means nothing usable was set."""
        if self.azure_ai_api_base:
            return self.azure_ai_api_base.rstrip("/")
        return derive_models_endpoint(self.foundry_project_endpoint)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> CrewConfig:
        """Build config from the environment (or a supplied mapping)."""
        env = os.environ if env is None else env
        endpoint = env.get("FOUNDRY_PROJECT_ENDPOINT") or env.get(
            "FOUNDRY_GPT_ENDPOINT", ""
        )
        try:
            max_tasks_per_poll = int(env.get("CREW_MAX_TASKS_PER_POLL", str(cls.max_tasks_per_poll)))
        except ValueError as exc:
            raise ConfigError("CREW_MAX_TASKS_PER_POLL must be a positive integer") from exc
        try:
            receiver_port = int(env.get("CREW_RECEIVER_PORT", str(cls.receiver_port)))
        except ValueError as exc:
            raise ConfigError("CREW_RECEIVER_PORT must be an integer") from exc
        reviewer_model = env.get("CREW_MODEL_REVIEWER", "gpt-6-2-sol")
        reviewer_effort = env.get("CREW_MODEL_REVIEWER_EFFORT") or None
        auditor_model = env.get("CREW_MODEL_AUDITOR") or reviewer_model
        auditor_effort = env.get("CREW_MODEL_AUDITOR_EFFORT") or reviewer_effort
        return cls(
            max_tasks_per_poll=max_tasks_per_poll,
            repo=env.get("CREW_REPO", ALLOWED_REPO),
            foundry_project_endpoint=endpoint,
            azure_openai_endpoint=env.get("AZURE_OPENAI_ENDPOINT", ""),
            azure_ai_api_key=env.get("AZURE_AI_API_KEY", ""),
            azure_ai_api_base=env.get("AZURE_AI_API_BASE", ""),
            key_vault_url=env.get("KEY_VAULT_URL", ""),
            github_token=env.get("GITHUB_TOKEN", ""),
            webhook_secret=env.get("CREW_WEBHOOK_SECRET", ""),
            job_name=env.get("CREW_JOB_NAME", cls.job_name),
            sandbox_job_name=env.get("CREW_SANDBOX_JOB_NAME", ""),
            sandbox_mailbox_url=env.get("CREW_SANDBOX_MAILBOX_URL", ""),
            github_app_id=env.get("CREW_GITHUB_APP_ID", ""),
            github_app_installation_id=env.get("CREW_GITHUB_APP_INSTALLATION_ID", ""),
            azure_subscription_id=env.get("CREW_AZURE_SUBSCRIPTION_ID", ""),
            azure_resource_group=env.get("CREW_AZURE_RESOURCE_GROUP", ""),
            receiver_port=receiver_port,
            planner_model=env.get("CREW_MODEL_PLANNER", "gpt-6-2-sol"),
            reviewer_model=reviewer_model,
            auditor_model=auditor_model,
            reviewer_effort=reviewer_effort,
            auditor_effort=auditor_effort,
            planner_effort=env.get("CREW_MODEL_PLANNER_EFFORT") or None,
            builder_effort=env.get("CREW_MODEL_BUILDER_EFFORT") or None,
            merger_effort=env.get("CREW_MODEL_MERGER_EFFORT") or None,
            builder_model=env.get("CREW_MODEL_BUILDER", "gpt-6-2-sol"),
            merger_model=env.get("CREW_MODEL_MERGER", "gpt-6-2-sol"),
            manager_model=env.get("CREW_MODEL_MANAGER", "gpt-6-2-sol"),
            budget_limit_usd=float(env.get("CREW_BUDGET_LIMIT_USD", str(cls.budget_limit_usd))),
            task_cost_limit_usd=float(env.get("CREW_TASK_COST_LIMIT_USD", "3.00")),
            task_time_limit_minutes=float(env.get("CREW_TASK_TIME_LIMIT_MINUTES", "59")),
            budget_spent_usd=float(env.get("CREW_BUDGET_SPENT_USD", "0")),
            deadline_iso=env.get("CREW_DEADLINE", cls.deadline_iso),
            ledger_path=env.get("CREW_LEDGER_PATH", "crew-ledger.jsonl"),
            ledger_table_url=env.get("CREW_LEDGER_TABLE_URL", ""),
            max_rounds=int(env.get("CREW_MAX_ROUNDS", "30")),
        )

    def validate(self) -> None:
        """Raise ValueError on config that cannot run a task.

        Does not check the GitHub token: local runs that only read or plan
        may not need it, and the tools fail clearly when it is missing.
        """
        problems: list[str] = []
        if self.repo != ALLOWED_REPO:
            problems.append(
                f"CREW_REPO must be {ALLOWED_REPO}, got {self.repo!r}"
            )
        endpoint = self.resolve_azure_openai_endpoint()
        if not endpoint:
            problems.append(
                "no usable chat endpoint: set AZURE_OPENAI_ENDPOINT, or "
                "FOUNDRY_PROJECT_ENDPOINT as a Foundry project or account endpoint"
            )
        elif not (urlparse(endpoint).hostname or "").endswith(
            _CLASSIC_ENDPOINT_SUFFIX
        ):
            problems.append(
                "AZURE_OPENAI_ENDPOINT must be a classic Azure OpenAI "
                f"endpoint (https://<account>.openai.azure.com), got {endpoint!r}"
            )
        if type(self.max_tasks_per_poll) is not int or self.max_tasks_per_poll <= 0:
            problems.append("CREW_MAX_TASKS_PER_POLL must be a positive integer")
        # Finite, not just positive: NaN passes every <= comparison
        # and infinity never trips the spend stop, so either one
        # silently disables the $190 stop (issue #492).
        for var, value in (
            ("CREW_BUDGET_LIMIT_USD", self.budget_limit_usd),
            ("CREW_TASK_COST_LIMIT_USD", self.task_cost_limit_usd),
            ("CREW_TASK_TIME_LIMIT_MINUTES", self.task_time_limit_minutes),
        ):
            if not math.isfinite(value) or value <= 0:
                problems.append(f"{var} must be finite and > 0")
        if not math.isfinite(self.budget_spent_usd) or self.budget_spent_usd < 0:
            problems.append("CREW_BUDGET_SPENT_USD must be finite and >= 0")
        # A naive or unparseable deadline otherwise surfaces as a
        # TypeError at the first stop check, mid-run (issue #492).
        try:
            deadline = parse_deadline(self.deadline_iso)
        except (ValueError, AttributeError):
            problems.append(
                "CREW_DEADLINE must be an ISO 8601 datetime with a "
                f"timezone, got {self.deadline_iso!r}"
            )
        else:
            if deadline.tzinfo is None:
                problems.append(
                    "CREW_DEADLINE must carry a timezone, "
                    f"got {self.deadline_iso!r}"
                )
        for var, value in (
            ("CREW_MODEL_REVIEWER_EFFORT", self.reviewer_effort),
            ("CREW_MODEL_AUDITOR_EFFORT", self.auditor_effort),
            ("CREW_MODEL_PLANNER_EFFORT", self.planner_effort),
            ("CREW_MODEL_BUILDER_EFFORT", self.builder_effort),
            ("CREW_MODEL_MERGER_EFFORT", self.merger_effort),
        ):
            if value is not None and value not in REASONING_EFFORTS:
                problems.append(
                    f"{var} must be one of {sorted(REASONING_EFFORTS)}, got {value!r}"
                )
        if problems:
            raise ValueError("; ".join(problems))


# Short name used by docs and tests.
Config = CrewConfig
