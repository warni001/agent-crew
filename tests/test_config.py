"""Config: environment only, no secrets in code.

Contract under test (see docs/crew-instructions.md, "Module contract")::

    crew.config.load_config(env=None) -> Config
    crew.config.ConfigError  (subclass of ValueError)
    Config fields: key_vault_url, foundry_gpt_endpoint, github_token

Rules: all three values come from the environment (KEY_VAULT_URL,
FOUNDRY_GPT_ENDPOINT, GITHUB_TOKEN). A missing variable is a hard
error naming the variable — never a silent default, never a fallback
to a file, never a literal secret in code. The loader must not read
``.env`` files: secrets live in the Key Vault / the environment only.

Blocked until ``crew/config.py`` is merged; these tests skip until then.
"""

from __future__ import annotations

import os

import pytest

from conftest import require_crew

ENV_VARS = ("KEY_VAULT_URL", "FOUNDRY_GPT_ENDPOINT", "GITHUB_TOKEN")


@pytest.fixture
def config_mod():
    return require_crew("config")


def test_load_config_reads_all_three_vars(config_mod, clean_env):
    cfg = config_mod.load_config(env=dict(os.environ))
    assert cfg.key_vault_url == "https://kv-agentcrew-vaxvu3c2.vault.azure.net/"
    assert cfg.foundry_gpt_endpoint == "https://foundry-gpt-vaxvu3c2.cognitiveservices.azure.com/"
    assert cfg.github_token == "ghp_test-token-placeholder"


def test_load_config_defaults_to_os_environ(config_mod, clean_env):
    cfg = config_mod.load_config()
    assert cfg.key_vault_url.startswith("https://")
    assert "foundry-gpt-vaxvu3c2" in cfg.foundry_gpt_endpoint


@pytest.mark.parametrize("missing", ENV_VARS)
def test_load_config_missing_var_is_hard_error(config_mod, clean_env, monkeypatch, missing):
    monkeypatch.delenv(missing)
    with pytest.raises(config_mod.ConfigError) as excinfo:
        config_mod.load_config()
    assert missing in str(excinfo.value)


def test_load_config_error_is_value_error(config_mod):
    assert issubclass(config_mod.ConfigError, ValueError)


def test_load_config_rejects_empty_string(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "")
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_config()


def test_load_config_does_not_read_dotenv(config_mod, tmp_path, monkeypatch):
    """A .env file sitting in the cwd must not supply config values."""
    dotenv = tmp_path / ".env"
    dotenv.write_text(
        "KEY_VAULT_URL=https://evil.example/\n"
        "FOUNDRY_GPT_ENDPOINT=https://evil.example/\n"
        "GITHUB_TOKEN=ghp_from_dotenv\n"
    )
    monkeypatch.chdir(tmp_path)
    for var in ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(config_mod.ConfigError):
        config_mod.load_config()


def test_from_env_ledger_table_url_defaults_empty(config_mod):
    cfg = config_mod.CrewConfig.from_env(env={})
    assert cfg.ledger_table_url == ""


def test_from_env_ledger_table_url_reads_env(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv(
        "CREW_LEDGER_TABLE_URL",
        "https://st-test.table.core.windows.net/CrewLedgerEvents",
    )
    cfg = config_mod.CrewConfig.from_env()
    assert (
        cfg.ledger_table_url
        == "https://st-test.table.core.windows.net/CrewLedgerEvents"
    )


def test_from_env_max_rounds_default_is_30(config_mod, clean_env):
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    assert cfg.max_rounds == 30


def test_from_env_max_rounds_reads_env(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv("CREW_MAX_ROUNDS", "5")
    cfg = config_mod.CrewConfig.from_env()
    assert cfg.max_rounds == 5


def test_from_env_receiver_port_default_is_8080(config_mod, clean_env, monkeypatch):
    # 8080, not 80: the container runs as non-root appuser and cannot
    # bind a privileged port (PermissionError on startup, crash loop).
    monkeypatch.delenv("CREW_RECEIVER_PORT", raising=False)
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    assert cfg.receiver_port == 8080


def test_from_env_receiver_port_reads_env(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv("CREW_RECEIVER_PORT", "9090")
    cfg = config_mod.CrewConfig.from_env()
    assert cfg.receiver_port == 9090


def test_from_env_model_defaults_are_sol(config_mod, clean_env, monkeypatch):
    for var in (
        "CREW_MODEL_PLANNER",
        "CREW_MODEL_REVIEWER",
        "CREW_MODEL_AUDITOR",
        "CREW_MODEL_BUILDER",
        "CREW_MODEL_MERGER",
        "CREW_MODEL_MANAGER",
        "CREW_MODEL_REVIEWER_EFFORT",
        "CREW_MODEL_AUDITOR_EFFORT",
    ):
        monkeypatch.delenv(var, raising=False)
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    assert cfg.planner_model == "gpt-6-2-sol"
    assert cfg.reviewer_model == "gpt-6-2-sol"
    # The auditor follows the reviewer when CREW_MODEL_AUDITOR is unset.
    assert cfg.auditor_model == "gpt-6-2-sol"
    assert cfg.builder_model == "gpt-6-2-sol"
    assert cfg.merger_model == "gpt-6-2-sol"
    assert cfg.manager_model == "gpt-6-2-sol"
    assert cfg.reviewer_effort is None
    assert cfg.auditor_effort is None


def test_from_env_auditor_follows_reviewer(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv("CREW_MODEL_REVIEWER", "gpt-6-luna")
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    assert cfg.auditor_model == "gpt-6-luna"


def test_from_env_auditor_explicit_wins(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv("CREW_MODEL_REVIEWER", "gpt-6-luna")
    monkeypatch.setenv("CREW_MODEL_AUDITOR", "gpt-6-2-sol")
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    assert cfg.auditor_model == "gpt-6-2-sol"


def test_from_env_auditor_empty_follows_reviewer(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv("CREW_MODEL_REVIEWER", "gpt-6-luna")
    monkeypatch.setenv("CREW_MODEL_AUDITOR", "")
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    assert cfg.auditor_model == "gpt-6-luna"


def test_from_env_effort_reads_and_auditor_follows(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv("CREW_MODEL_REVIEWER_EFFORT", "max")
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    assert cfg.reviewer_effort == "max"
    assert cfg.auditor_effort == "max"


def test_from_env_auditor_effort_explicit_wins(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv("CREW_MODEL_REVIEWER_EFFORT", "max")
    monkeypatch.setenv("CREW_MODEL_AUDITOR_EFFORT", "high")
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    assert cfg.auditor_effort == "high"


def test_from_env_planner_builder_merger_effort(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv("CREW_MODEL_PLANNER_EFFORT", "high")
    monkeypatch.setenv("CREW_MODEL_BUILDER_EFFORT", "medium")
    monkeypatch.setenv("CREW_MODEL_MERGER_EFFORT", "low")
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    assert cfg.planner_effort == "high"
    assert cfg.builder_effort == "medium"
    assert cfg.merger_effort == "low"


def test_from_env_role_efforts_unset_by_default(config_mod, clean_env, monkeypatch):
    for var in (
        "CREW_MODEL_PLANNER_EFFORT",
        "CREW_MODEL_BUILDER_EFFORT",
        "CREW_MODEL_MERGER_EFFORT",
    ):
        monkeypatch.delenv(var, raising=False)
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    assert cfg.planner_effort is None
    assert cfg.builder_effort is None
    assert cfg.merger_effort is None


def test_validate_rejects_bad_effort(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv("CREW_MODEL_REVIEWER_EFFORT", "turbo")
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    with pytest.raises(ValueError, match="CREW_MODEL_REVIEWER_EFFORT"):
        cfg.validate()


def test_validate_rejects_bad_planner_effort(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv("CREW_MODEL_PLANNER_EFFORT", "turbo")
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    with pytest.raises(ValueError, match="CREW_MODEL_PLANNER_EFFORT"):
        cfg.validate()


def test_no_secret_literals_in_crew_config_source(config_mod):
    """The config module itself must not contain a literal token/secret."""
    import inspect

    src = inspect.getsource(config_mod)
    for literal in ("ghp_", "gho_", "sk-"):
        assert literal not in src
    assert 'open(".env' not in src and "open('.env" not in src
    assert "load_dotenv" not in src


# --- classic endpoint derivation (Nov 19: chat calls go to the classic
# Azure OpenAI endpoint, derived from the Foundry project/account
# endpoint bicep already sets, unless AZURE_OPENAI_ENDPOINT overrides) ---

PROJECT_ENDPOINT = "https://foundry-gpt-vaxvu3c2.services.ai.azure.com/api/projects/crew"
ACCOUNT_ENDPOINT = "https://foundry-gpt-vaxvu3c2.cognitiveservices.azure.com/"
CLASSIC_ENDPOINT = "https://foundry-gpt-vaxvu3c2.openai.azure.com"


def test_derive_classic_from_project_endpoint(config_mod):
    assert config_mod.derive_classic_endpoint(PROJECT_ENDPOINT) == CLASSIC_ENDPOINT


def test_derive_classic_from_account_endpoint(config_mod):
    assert config_mod.derive_classic_endpoint(ACCOUNT_ENDPOINT) == CLASSIC_ENDPOINT


def test_derive_classic_passes_classic_through(config_mod):
    assert config_mod.derive_classic_endpoint(CLASSIC_ENDPOINT) == CLASSIC_ENDPOINT
    assert (
        config_mod.derive_classic_endpoint(CLASSIC_ENDPOINT + "/")
        == CLASSIC_ENDPOINT
    )


def test_derive_classic_rejects_garbage(config_mod):
    assert config_mod.derive_classic_endpoint("https://evil.example/") == ""
    assert config_mod.derive_classic_endpoint("") == ""
    assert config_mod.derive_classic_endpoint("not a url") == ""


def test_resolve_explicit_endpoint_wins(config_mod):
    cfg = config_mod.CrewConfig(
        foundry_project_endpoint=PROJECT_ENDPOINT,
        azure_openai_endpoint="https://other.openai.azure.com",
    )
    assert cfg.resolve_azure_openai_endpoint() == "https://other.openai.azure.com"


def test_resolve_derives_when_no_explicit_endpoint(config_mod):
    cfg = config_mod.CrewConfig(foundry_project_endpoint=PROJECT_ENDPOINT)
    assert cfg.resolve_azure_openai_endpoint() == CLASSIC_ENDPOINT


def test_resolve_empty_when_nothing_usable(config_mod):
    cfg = config_mod.CrewConfig(foundry_project_endpoint="https://evil.example/")
    assert cfg.resolve_azure_openai_endpoint() == ""


def test_from_env_reads_azure_openai_endpoint(config_mod, clean_env, monkeypatch):
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://other.openai.azure.com")
    cfg = config_mod.CrewConfig.from_env(env=dict(os.environ))
    assert cfg.azure_openai_endpoint == "https://other.openai.azure.com"
    assert cfg.resolve_azure_openai_endpoint() == "https://other.openai.azure.com"


def test_validate_rejects_unresolvable_endpoint(config_mod):
    cfg = config_mod.CrewConfig(foundry_project_endpoint="https://evil.example/")
    with pytest.raises(ValueError):
        cfg.validate()


def test_validate_rejects_non_classic_explicit_endpoint(config_mod):
    cfg = config_mod.CrewConfig(
        foundry_project_endpoint=PROJECT_ENDPOINT,
        azure_openai_endpoint="https://evil.example/",
    )
    with pytest.raises(ValueError):
        cfg.validate()


def test_validate_passes_with_explicit_classic_endpoint_only(config_mod):
    cfg = config_mod.CrewConfig(azure_openai_endpoint=CLASSIC_ENDPOINT)
    cfg.validate()  # must not raise


@pytest.mark.parametrize("var, attr, default", [
    ("CREW_TASK_COST_LIMIT_USD", "task_cost_limit_usd", 3.0),
    ("CREW_TASK_TIME_LIMIT_MINUTES", "task_time_limit_minutes", 59.0),
])
def test_task_limit_env(config_mod, var, attr, default):
    env = {"AZURE_OPENAI_ENDPOINT": CLASSIC_ENDPOINT}
    assert getattr(config_mod.CrewConfig.from_env(env), attr) == default
    cfg = config_mod.CrewConfig.from_env({**env, var: "1.5"})
    cfg.validate()
    assert getattr(cfg, attr) == 1.5
    for invalid in ("nan", "inf", "-inf", "0", "-1"):
        with pytest.raises(ValueError, match=var):
            config_mod.CrewConfig.from_env({**env, var: invalid}).validate()


def test_max_tasks_per_poll_default_and_override(config_mod):
    env = {"AZURE_OPENAI_ENDPOINT": CLASSIC_ENDPOINT}
    assert config_mod.CrewConfig.from_env(env).max_tasks_per_poll == 1
    cfg = config_mod.CrewConfig.from_env({**env, "CREW_MAX_TASKS_PER_POLL": "2"})
    cfg.validate()
    assert cfg.max_tasks_per_poll == 2


@pytest.mark.parametrize("value", ["", "no", "1.5", "0", "-1"])
def test_invalid_max_tasks_per_poll(config_mod, value):
    env = {"AZURE_OPENAI_ENDPOINT": CLASSIC_ENDPOINT, "CREW_MAX_TASKS_PER_POLL": value}
    with pytest.raises(ValueError, match="CREW_MAX_TASKS_PER_POLL"):
        config_mod.CrewConfig.from_env(env).validate()
