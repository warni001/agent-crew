"""Builder shell: framework LocalShellTool + ShellPolicy (issue #199).

Contract: the builder's shell comes from agent-framework-tools, not
a hand-rolled runner. The policy carries the allowlist, `git apply`
is denied outright (denylist first), standalone shell operators are
refused quoting-aware, and pytest runs only through run_pytest
(offline containment the framework session cannot provide).
"""

from __future__ import annotations

import asyncio
import logging

import pytest

from conftest import require_crew

try:
    from agent_framework_tools.shell import ShellRequest
except ModuleNotFoundError:
    pytest.skip(
        "agent-framework-tools not installed", allow_module_level=True
    )


@pytest.fixture
def tools_mod():
    return require_crew("tools")


def _decide(tools_mod, command):
    return tools_mod.build_builder_shell_policy().evaluate(
        ShellRequest(command=command)
    )


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git diff --stat",
        "git branch --show-current",
        "git log --oneline -5",
        "git grep -E 'a|b' -- tests",
        "ls crew",
        "cat ponytail.md",
        "pwd",
        "python -m compileall crew",
        "python -m pip list",
        "id",
        "id -u",
        "whoami",
        "uname -a",
        "which python",
        "head ponytail.md",
        "tail ponytail.md",
        "wc -l ponytail.md",
        "python -c \"import os; print('GITHUB_TOKEN: present' if 'GITHUB_TOKEN' in os.environ else 'GITHUB_TOKEN: absent')\"",
        "python -c \"import os; print('CREW_GITHUB_APP_ID: present' if 'CREW_GITHUB_APP_ID' in os.environ else 'CREW_GITHUB_APP_ID: absent')\"",
    ],
)
def test_policy_allows_allowlisted_commands(tools_mod, command):
    assert _decide(tools_mod, command).decision == "allow"


@pytest.mark.parametrize(
    "command",
    [
        "git apply fix.patch",
        "git status; git apply fix.patch",
        "GIT APPLY fix.patch",
    ],
)
def test_policy_denies_git_apply_anywhere(tools_mod, command):
    decision = _decide(tools_mod, command)
    assert decision.decision == "deny"
    assert "denylist" in decision.reason


@pytest.mark.parametrize(
    "command",
    [
        "pytest tests/test_x.py -q",
        "python -m pytest -q",
        "echo hello",
        "rm -rf /",
        "gh pr list",
        "az account show",
        "env",
        "printenv GITHUB_TOKEN",
        "python -c \"import os; print(os.environ['GITHUB_TOKEN'])\"",
        "python -c \"import os; print(os.getenv('GITHUB_TOKEN'))\"",
        "python -c \"import os; print(os.environ.get('GITHUB_TOKEN'))\"",
        "python -c \"import subprocess; subprocess.run(['id'])\"",
        "python -c \"import os; print('A: present' if 'B' in os.environ else 'C: absent')\"",
    ],
)
def test_policy_denies_outside_allowlist(tools_mod, command):
    assert _decide(tools_mod, command).decision == "deny"


def test_policy_denies_empty_command(tools_mod):
    assert _decide(tools_mod, "").decision == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "git status | cat x",
        "git status && git log",
        "git status; git log",
        "git status; rm -rf /",
        "git commit -m \"x$(whoami)\"",
        "git log --oneline `date`",
    ],
)
def test_policy_refuses_standalone_operators(tools_mod, command):
    decision = _decide(tools_mod, command)
    assert decision.decision == "deny"
    assert "operator" in decision.reason


def test_policy_passes_quoted_regex_as_one_argument(tools_mod):
    # #158: a pipe alternation inside quotes is data, not an operator.
    assert (
        _decide(tools_mod, "git grep -E 'a|b' -- tests").decision == "allow"
    )
    # Same for a semicolon inside a quoted commit message.
    assert _decide(tools_mod, "git commit -m 'a;b'").decision == "allow"


def test_operator_refusal_is_logged(tools_mod, caplog):
    with caplog.at_level(logging.WARNING, logger="crew.tools"):
        decision = _decide(tools_mod, "git status | cat x")
    assert decision.decision == "deny"
    assert any("shell operator" in r.message for r in caplog.records)


def test_shell_tool_is_stateless_with_crew_limits(tools_mod, tmp_path):
    shell = tools_mod.build_builder_shell(workdir=str(tmp_path))
    assert shell._mode == "stateless"
    assert shell._timeout == 300
    func = shell.as_function()
    assert func.name == "run_shell"
    assert func.approval_mode == "never_require"


def test_shell_tool_runs_allowed_command_and_returns_denial_as_text(
    tools_mod, tmp_path
):
    shell = tools_mod.build_builder_shell(workdir=str(tmp_path))
    func = shell.as_function()
    assert asyncio.run(func.func("pwd")).strip().startswith(str(tmp_path))
    denial = asyncio.run(func.func("git apply fix.patch"))
    assert "Command rejected by policy" in denial
    assert "denylist" in denial


def test_builder_agent_receives_run_shell_tool():
    # The agent receives an RPC tool; only the worker installs LocalShellTool.
    roles = require_crew("roles")
    config_mod = require_crew("config")
    env = {
        "FOUNDRY_PROJECT_ENDPOINT": "https://foundry-gpt-vaxvu3c2.cognitiveservices.azure.com/",
        "KEY_VAULT_URL": "https://kv-example.vault.azure.net/",
        "GITHUB_TOKEN": "token",
    }
    config = config_mod.CrewConfig.from_env(env=env)
    builder = roles.build_roles(config)["builder"]
    tools = builder.default_options["tools"]
    names = [t.name for t in tools]
    assert "run_shell" in names
    shell = next(t for t in tools if t.name == "run_shell")
    with pytest.raises(RuntimeError, match="no active builder sandbox"):
        asyncio.run(shell.func(command="pwd"))
    for name in ("view_file", "create_file", "edit_file", "insert_file"):
        assert name in names
    assert "write_file" not in names
    instructions = builder.default_options["instructions"]
    assert "reproduce first" in instructions.lower()
    assert "never run git apply" in instructions.lower()
