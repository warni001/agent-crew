from agent_framework_tools.shell import ShellRequest
from pytest_bdd import given, parsers, scenarios, then, when

from crew.tools import build_builder_shell_policy

scenarios("features/builder_scripts_allowlist.feature")


@given(parsers.parse('the repository checkout contains "{path}"'), target_fixture="checkout")
def repository_checkout(repo_root, path):
    assert (repo_root / path).is_file()
    return repo_root


@given(parsers.parse('the checkout contains a file at "{path}"'), target_fixture="checkout")
def temporary_checkout(tmp_path, path):
    script = tmp_path / path
    script.parent.mkdir(parents=True, exist_ok=True)
    script.touch(mode=0o700)
    return tmp_path


@when(parsers.parse('the builder shell policy checks "{command}"'), target_fixture="decision")
def check_command(checkout, command):
    policy = build_builder_shell_policy()
    return policy.evaluate(ShellRequest(command=command, workdir=str(checkout)))


@then("the decision names the denylist")
def check_denylist(decision):
    assert "denylist" in decision.reason


@then(parsers.parse('the decision is "{expected}"'))
def check_decision(decision, expected):
    assert decision.decision == expected, decision.reason
