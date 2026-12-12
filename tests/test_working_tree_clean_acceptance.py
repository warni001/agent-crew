"""Working-tree cleanliness (issue #499).

The default ledger path is relative, so a test driving orchestration
with a bare ``CrewConfig()`` that reaches a plan-gate rejection used
to record the rejection into ``crew-ledger.jsonl`` in the repo root.
Scenario 2's full-suite claim is verified by running the suite in a
clean worktree; in-suite, the checkable halves are that the default
ledger write never lands in the working tree and that the suite's
artifacts are ignored metadata.
"""

import subprocess

import pytest
from pytest_bdd import given, scenarios, then, when

from conftest import REPO_ROOT, require_crew
from test_plan_listing import _plan_response

scenarios("features/working_tree_clean.feature")


@pytest.fixture
def flow():
    return require_crew("orchestration")


@given("a test driving orchestration with a default config",
       target_fixture="default_config")
def default_config(monkeypatch, tmp_path):
    # Run from an empty directory standing in for the repo root, so
    # any relative-path write is visible as a new file there. It is a
    # subdirectory, not tmp_path itself: isolated test state belongs
    # outside the tree, exactly as in a real suite run.
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.chdir(checkout)
    config_mod = require_crew("config")
    return config_mod.CrewConfig()


@when("a plan is rejected at the gate")
def plan_rejected(flow, default_config):
    problem = flow._plan_read_problem(_plan_response(files=[]))
    assert problem is not None and problem.code == "plan_no_files"
    flow._record_plan_gate_rejection(default_config, None, problem, 1)


@then("no crew-ledger.jsonl appears in the working tree")
def no_ledger_in_tree(tmp_path):
    assert not (tmp_path / "checkout" / "crew-ledger.jsonl").exists()


@given("a clean checkout", target_fixture="checkout")
def clean_checkout():
    return REPO_ROOT


@when("the offline suite runs to completion")
def suite_runs():
    # The suite itself is the run; this scenario pins the artifacts
    # a run may leave. The end-to-end clean-tree check is a suite run
    # in a clean worktree followed by `git status`.
    pass


@then("git status is clean — no untracked or modified files outside ignored metadata")
def artifacts_are_ignored(checkout):
    for artifact in ("crew-ledger.jsonl", ".pytest_cache/"):
        result = subprocess.run(
            ["git", "check-ignore", "-q", artifact],
            cwd=checkout, capture_output=True,
        )
        assert result.returncode == 0, f"{artifact} is not ignored metadata"


@given("a configured ledger path", target_fixture="configured_ledger")
def configured_ledger(tmp_path):
    ledger_mod = require_crew("ledger")
    return ledger_mod.review_ledger(str(tmp_path / "configured.jsonl"))


@when("the crew records an event")
def record_event(configured_ledger):
    configured_ledger.record("plan_gate_rejection", issue_number=None,
                             code="plan_no_files", target="Files",
                             detail="test", rejection_number=1)


@then("the event lands at the configured path")
def event_at_configured_path(configured_ledger, tmp_path):
    rows = configured_ledger.entries()
    assert [row["code"] for row in rows] == ["plan_no_files"]
    assert (tmp_path / "configured.jsonl").exists()
