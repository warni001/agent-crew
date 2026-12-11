"""Tested-tree publication gate (issue #448).

Acceptance (from the issue, in Gherkin):
  Feature: Tested-tree publication
    Scenario: An untested tree cannot publish
      Given a candidate tree with no recorded full-suite pass
      When the builder pushes or opens a PR
      Then publication is refused
    Scenario: An edit invalidates the proof
      Given a recorded full-suite pass for a tree
      When the tree is edited or rebased
      Then the proof is invalid and a fresh full run is required

Offline: disposable git checkouts; the gh CLI is never invoked — the
gate refuses before any gh call, and the allow-path tests stub _run.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import require_crew

try:
    from agent_framework_tools.shell import ShellRequest
except ModuleNotFoundError:  # pragma: no cover - suite without the SDK
    ShellRequest = None  # type: ignore[assignment]

FOOTER = "Skipped: none\nNot checked: none\nRisk: low\n"


@pytest.fixture
def tools_mod():
    return require_crew("tools")


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def _reset_proof(tools_mod):
    tools_mod._FULL_SUITE_PROOF = None
    yield
    tools_mod._FULL_SUITE_PROOF = None


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def _write(workdir: Path, name: str, text: str) -> Path:
    path = workdir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def git_repo(workdir):
    _git("init", "-b", "main")
    _git("config", "user.name", "Offline Test")
    _git("config", "user.email", "test@example.com")
    _write(workdir, "a.py", "def hello():\n    return 1\n")
    _git("add", "a.py")
    _git("commit", "-m", "start")
    return workdir


def _fingerprint(tools_mod) -> str:
    return tools_mod._candidate_tree_fingerprint()


# --- fingerprint identity -------------------------------------------------


def test_fingerprint_stable_for_same_tree(tools_mod, git_repo):
    assert _fingerprint(tools_mod) == _fingerprint(tools_mod)


def test_fingerprint_changes_on_tracked_edit(tools_mod, git_repo):
    before = _fingerprint(tools_mod)
    _write(git_repo, "a.py", "def hello():\n    return 2\n")
    assert _fingerprint(tools_mod) != before


def test_fingerprint_changes_on_untracked_content(tools_mod, git_repo):
    before = _fingerprint(tools_mod)
    _write(git_repo, "new.py", "x = 1\n")
    added = _fingerprint(tools_mod)
    assert added != before
    _write(git_repo, "new.py", "x = 2\n")
    assert _fingerprint(tools_mod) != added


def test_fingerprint_survives_committing_same_content(tools_mod, git_repo):
    # On a task branch (the production shape): committing on the branch
    # does not move main, so the merge base — and the fingerprint — hold.
    _git("checkout", "-b", "crew/task-448")
    _write(git_repo, "a.py", "def hello():\n    return 2\n")
    before = _fingerprint(tools_mod)
    _git("add", "-A")
    _git("commit", "-m", "same content")
    assert _fingerprint(tools_mod) == before


def test_fingerprint_survives_committing_new_untracked_file(tools_mod, git_repo):
    # Issue #470: a file untracked at suite-run time contributes through
    # the untracked hash; once committed it contributes through the
    # tracked tree. Same content, so the fingerprint must hold.
    _git("checkout", "-b", "crew/task-470")
    _write(git_repo, "new.py", "x = 1\n")
    before = _fingerprint(tools_mod)
    _git("add", "new.py")
    _git("commit", "-m", "add new file")
    assert _fingerprint(tools_mod) == before


def test_fingerprint_survives_committing_new_executable_file(tools_mod, git_repo):
    # The mode is part of the fingerprint: an untracked executable
    # records 100755, which is what git records on commit.
    _git("checkout", "-b", "crew/task-470")
    path = _write(git_repo, "run.sh", "#!/bin/sh\n")
    os.chmod(path, 0o755)
    before = _fingerprint(tools_mod)
    _git("add", "run.sh")
    _git("commit", "-m", "add script")
    assert _fingerprint(tools_mod) == before


def test_fingerprint_survives_committing_new_symlink(tools_mod, git_repo):
    # A symlink records mode 120000 both untracked and committed.

    _git("checkout", "-b", "crew/task-470")
    os.symlink("a.py", git_repo / "link.py")
    before = _fingerprint(tools_mod)
    _git("add", "link.py")
    _git("commit", "-m", "add link")
    assert _fingerprint(tools_mod) == before


def test_fingerprint_changes_on_tracked_mode_change(tools_mod, git_repo):

    before = _fingerprint(tools_mod)
    os.chmod(git_repo / "a.py", 0o755)
    assert _fingerprint(tools_mod) != before


def test_fingerprint_changes_on_rebase(tools_mod, git_repo):
    _git("checkout", "-b", "crew/task-448")
    before = _fingerprint(tools_mod)
    _git("checkout", "main")
    _write(git_repo, "a.py", "def hello():\n    return 3\n")
    _git("add", "a.py")
    _git("commit", "-m", "advance main")
    _git("checkout", "crew/task-448")
    _git("rebase", "main")
    assert _fingerprint(tools_mod) != before


# --- the gate itself ------------------------------------------------------


def test_require_tested_tree_refuses_without_proof(tools_mod, git_repo):
    with pytest.raises(ValueError, match="no recorded full-suite pass"):
        tools_mod._require_tested_tree()


def test_require_tested_tree_refuses_stale_proof(tools_mod, git_repo):
    tools_mod._FULL_SUITE_PROOF = _fingerprint(tools_mod)
    _write(git_repo, "a.py", "def hello():\n    return 2\n")
    with pytest.raises(ValueError, match="tree changed since the last full-suite pass"):
        tools_mod._require_tested_tree()


def test_require_tested_tree_accepts_matching_proof(tools_mod, git_repo):
    tools_mod._FULL_SUITE_PROOF = _fingerprint(tools_mod)
    tools_mod._require_tested_tree()


# --- recording the proof through run_pytest -------------------------------


def _stub_run(tools_mod, monkeypatch, pytest_result="2 passed"):
    orig_run = tools_mod._run

    def fake_run(cmd, *args, **kwargs):
        if cmd[1:] == ["-m", "pytest", "-q"]:
            return pytest_result
        if cmd[1:2] == ["-m"] and cmd[2] == "pytest":
            return "1 passed"
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    return orig_run


def test_full_suite_success_records_proof(tools_mod, git_repo, monkeypatch):
    failures: set[str] = {"stale-node"}
    token = tools_mod._pytest_failures.set(failures)
    try:
        _stub_run(tools_mod, monkeypatch)
        tools_mod.run_pytest()
    finally:
        tools_mod._pytest_failures.reset(token)
    assert failures == set()
    assert tools_mod._FULL_SUITE_PROOF == _fingerprint(tools_mod)


def test_targeted_success_leaves_proof_alone(tools_mod, git_repo, monkeypatch):
    _stub_run(tools_mod, monkeypatch)
    tools_mod.run_pytest("tests/test_x.py::test_y")
    assert tools_mod._FULL_SUITE_PROOF is None
    tools_mod._FULL_SUITE_PROOF = _fingerprint(tools_mod)
    tools_mod.run_pytest("tests/test_x.py::test_y")
    assert tools_mod._FULL_SUITE_PROOF == _fingerprint(tools_mod)


def test_failure_with_nodes_records_nodes_and_clears_proof(
    tools_mod, git_repo, monkeypatch
):
    tools_mod._FULL_SUITE_PROOF = _fingerprint(tools_mod)
    failures: set[str] = set()
    token = tools_mod._pytest_failures.set(failures)
    output = (
        "long traceback\n"
        + "=== short test summary info ===\n"
        + "FAILED tests/test_x.py::test_y - AssertionError\n"
    )
    orig_run = tools_mod._run

    def fake_run(cmd, *args, **kwargs):
        if cmd[1:] == ["-m", "pytest", "-q"]:
            raise tools_mod._CommandFailed("pytest failed", output)
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    try:
        with pytest.raises(tools_mod._CommandFailed):
            tools_mod.run_pytest()
    finally:
        tools_mod._pytest_failures.reset(token)
    assert failures == {"tests/test_x.py::test_y"}
    assert tools_mod._FULL_SUITE_PROOF is None


def test_failure_without_nodes_records_sentinel(tools_mod, git_repo, monkeypatch):
    tools_mod._FULL_SUITE_PROOF = _fingerprint(tools_mod)
    failures: set[str] = set()
    token = tools_mod._pytest_failures.set(failures)
    orig_run = tools_mod._run

    def fake_run(cmd, *args, **kwargs):
        if cmd[1:] == ["-m", "pytest", "-q"]:
            raise tools_mod._CommandFailed("interrupted", "no summary available")
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    try:
        with pytest.raises(tools_mod._CommandFailed):
            tools_mod.run_pytest()
    finally:
        tools_mod._pytest_failures.reset(token)
    assert failures == {tools_mod._UNPARSED_PYTEST_FAILURE}
    assert tools_mod._FULL_SUITE_PROOF is None


# --- publication refusals ---------------------------------------------------


def test_commit_and_push_refuses_without_proof(tools_mod, git_repo):
    _git("checkout", "-b", "crew/task-448")
    _write(git_repo, "a.py", "def hello():\n    return 2\n")
    head_before = _git("rev-parse", "HEAD")
    with pytest.raises(ValueError, match="no recorded full-suite pass"):
        tools_mod.commit_and_push("test change")
    # Refused before staging: no commit, change still unstaged.
    assert _git("rev-parse", "HEAD") == head_before
    assert _git("diff", "--cached", "--name-only") == ""


def test_commit_and_push_refuses_stale_proof(tools_mod, git_repo):
    _git("checkout", "-b", "crew/task-448")
    tools_mod._FULL_SUITE_PROOF = _fingerprint(tools_mod)
    _write(git_repo, "a.py", "def hello():\n    return 2\n")
    with pytest.raises(ValueError, match="tree changed since the last full-suite pass"):
        tools_mod.commit_and_push("test change")


def test_commit_and_push_allows_matching_proof_and_proof_survives_commit(
    tools_mod, git_repo, monkeypatch
):
    _git("checkout", "-b", "crew/task-448")
    _write(git_repo, "a.py", "def hello():\n    return 2\n")
    tools_mod._FULL_SUITE_PROOF = _fingerprint(tools_mod)
    orig_run = tools_mod._run

    def fake_run(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "push"]:
            return ""
        if cmd[:2] == ["git", "ls-remote"]:
            head = _git("rev-parse", "HEAD")
            return f"{head}\trefs/heads/crew/task-448\n"
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    result = tools_mod.commit_and_push("test change")
    assert "committed and pushed" in result
    assert _git("log", "--oneline", "-1").endswith("test change")
    # The committed tree is the tested tree: open_pr must still pass.
    tools_mod._require_tested_tree()


def test_commit_and_push_new_file_then_gate_passes(
    tools_mod, git_repo, monkeypatch
):
    # Issue #470: the new file was untracked at suite-run time and is
    # committed by commit_and_push; open_pr's gate must still pass.
    _git("checkout", "-b", "crew/task-470")
    _write(git_repo, "new.py", "x = 1\n")
    tools_mod._FULL_SUITE_PROOF = _fingerprint(tools_mod)
    orig_run = tools_mod._run

    def fake_run(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "push"]:
            return ""
        if cmd[:2] == ["git", "ls-remote"]:
            head = _git("rev-parse", "HEAD")
            return f"{head}\trefs/heads/crew/task-470\n"
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    result = tools_mod.commit_and_push("add new file")
    assert "committed and pushed" in result
    assert _git("log", "--oneline", "-1").endswith("add new file")
    tools_mod._require_tested_tree()


def test_open_pr_refuses_without_proof(tools_mod, git_repo):
    with pytest.raises(ValueError, match="no recorded full-suite pass"):
        tools_mod.open_pr(
            "warni001/agent-crew", "title", "body\n\n" + FOOTER,
            head="crew/task-448",
        )


def test_open_pr_refuses_stale_proof(tools_mod, git_repo):
    tools_mod._FULL_SUITE_PROOF = _fingerprint(tools_mod)
    _write(git_repo, "a.py", "def hello():\n    return 2\n")
    with pytest.raises(ValueError, match="tree changed since the last full-suite pass"):
        tools_mod.open_pr(
            "warni001/agent-crew", "title", "body\n\n" + FOOTER,
            head="crew/task-448",
        )


def test_open_pr_allows_matching_proof(tools_mod, git_repo, monkeypatch):
    tools_mod._FULL_SUITE_PROOF = _fingerprint(tools_mod)
    seen: list[list[str]] = []
    orig_run = tools_mod._run

    def fake_run(cmd, *args, **kwargs):
        seen.append(cmd)
        if cmd and cmd[0] == "gh":
            return "https://github.com/warni001/agent-crew/pull/999\n"
        return orig_run(cmd, *args, **kwargs)

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    url = tools_mod.open_pr(
        "warni001/agent-crew", "title", "body\n\n" + FOOTER,
        head="crew/task-448",
    )
    assert url == "https://github.com/warni001/agent-crew/pull/999\n"
    assert any(cmd[:3] == ["gh", "pr", "create"] for cmd in seen)


# --- the shell cannot push around the gate --------------------------------


@pytest.mark.skipif(ShellRequest is None, reason="agent-framework-tools not installed")
@pytest.mark.parametrize(
    "command",
    [
        "git push origin crew/task-448",
        "git push --force-with-lease origin crew/task-448",
    ],
)
def test_shell_policy_denies_git_push(tools_mod, command):
    decision = tools_mod.build_builder_shell_policy().evaluate(
        ShellRequest(command=command)
    )
    assert decision.decision == "deny"


@pytest.mark.skipif(ShellRequest is None, reason="agent-framework-tools not installed")
def test_shell_policy_still_allows_git_status(tools_mod):
    decision = tools_mod.build_builder_shell_policy().evaluate(
        ShellRequest(command="git status")
    )
    assert decision.decision == "allow"
