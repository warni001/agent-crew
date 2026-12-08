"""Unit tests for the plan-gate executability classifier (#369).

The gate is whitelist-only: allowed means on the allowlist, and the
denylist is not consulted — so `git apply` passes here (it matches
`^git `) and is caught at runtime by the denylist backstop.
"""
import pytest

from crew.orchestration import _plan_executability_problem


@pytest.mark.parametrize("span,flagged", [
    # Single tokens: only a tool the builder lacks is flagged.
    ("env", False),
    ("crew/orchestration.py", False),
    ("None", False),
    ("check_review_sign_off", True),
    ("read_pr", True),
    ("write_file", True),
    ("git_diff", False),
    # Multi-word prose is not a command.
    ('Grants: ["env"]', False),
    ("the denial is routed", False),
    ("no grant references", False),
    # Call-shaped spans are signatures, not commands (#371).
    ('shell_command_counts(issue_number, *, decision="allow")', False),
    ("record(event, **fields)", False),
    ("shell_commands (issue_number)", False),
    ("shell_commands(issue_number)", False),
    # Bare shell-log counting keys are mentions, not commands (#371).
    ("pip index versions", False),
    ("pip show", False),
    ("pip download", False),
    ("pip list", False),
    # Exact match only: a key with an argument is a real invocation.
    ("pip index versions litellm", True),
    ("pip show litellm", True),
    # Allowlisted commands pass; the denylist is not consulted.
    ("git apply", False),
    ("git diff", False),
    ("python -m pip install requests", False),
    ("git diff | head -20", False),
    ("curl https://example.com", False),
    ("find . -name '*.py'", False),
    # Not in the allowlist: rejected.
    ("rm -rf /tmp/x", True),
    ("pytest tests/test_routing.py", True),
    ("pip install requests", True),
    ("curl -X POST https://example.com", True),
    ("git diff | rm -rf /tmp", True),
    # A span spanning lines, and a backtick inside a quoted command,
    # reach the shell check (#393).
    ("git status\nenv", True),
    ('git log --grep="x `y` z"', True),
    # A newline or carriage return with no spaces is still a command,
    # not a single identifier (#400).
    ("env\npwd", True),
    ("env\rpwd", True),
])
def test_executability_classifier(span, flagged):
    problem = _plan_executability_problem(f"When the builder runs `{span}`")
    if flagged:
        assert problem is not None
        assert problem.code == "plan_unexecutable"
        assert problem.target == span
    else:
        assert problem is None
