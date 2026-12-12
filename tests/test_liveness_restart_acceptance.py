"""Liveness restarts a stuck batch without a GitHub credential (issue #488).

```gherkin
Feature: Liveness restarts a stuck batch without a GitHub credential (in Gherkin)
  Scenario: A stuck batch restarts with no gh credential available
    Given a batch in Phase retry with a pending trigger, and no GitHub token in the environment
    When _run_liveness runs
    Then a Job is started for the batch, with no GitHub call made
  Scenario: A restarted batch for a since-closed issue runs no task
    Given a batch whose trigger issue has closed since admission
    When the restarted batch runs
    Then the delivery is completed as stale and no task effect runs
  Scenario: A live batch is still never disturbed
    Given a batch in Phase running with a live execution
    When _run_liveness runs
    Then no Job is started and the run exits 0
```

The liveness Job deliberately carries no GitHub credential, so its
restart path must not call GitHub: it restarts already-admitted work
and the authenticated batch rechecks eligibility before any task
effect. The receiver, reconcile, and batch handoff keep the
issue-open check exactly as before.
"""

from unittest.mock import Mock
from uuid import uuid4

from crew import __main__ as main_mod
from crew.config import CrewConfig
from crew.dispatch import Dispatcher
from crew.jobs import JobError
from test_dispatch import MemoryStore


def _config(tmp_path):
    return CrewConfig(ledger_path=str(tmp_path / "ledger.jsonl"),
                      deadline_iso="2099-01-01T00:00:00Z")


def _retry_dispatcher(monkeypatch):
    """A batch in Phase retry after a failed start, whose GitHub
    check now fails the way unauthenticated `gh api` does."""
    start = Mock(side_effect=[TimeoutError("ARM call timed out"), "execution-2"])
    dispatcher = Dispatcher(MemoryStore(), start, lambda _number: True)
    delivery = str(uuid4())
    assert dispatcher.admit(delivery, 42)
    try:
        dispatcher.start_current(delivery)
    except TimeoutError:
        pass
    state, _ = dispatcher.store.get("owner")
    assert state["Phase"] == "retry"
    start.reset_mock()
    start.side_effect = None
    start.return_value = "execution-2"
    # The liveness environment: no credential, so the check raises.
    dispatcher.issue_is_open = Mock(
        side_effect=JobError("could not verify whether issue #42 is open"))
    monkeypatch.setattr(main_mod, "build_dispatcher", Mock(return_value=dispatcher))
    return dispatcher, delivery


def test_liveness_restarts_retry_batch_without_github_call(monkeypatch, tmp_path):
    """Phase retry, no GitHub token: a Job starts and the GitHub
    check is never made."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    dispatcher, _delivery = _retry_dispatcher(monkeypatch)
    token = dispatcher.token()
    monkeypatch.setattr(main_mod.jobs, "execution_status",
                        Mock(return_value="Running"))
    assert main_mod._run_liveness(_config(tmp_path)) == 0
    dispatcher.start.assert_called_once_with(token)
    dispatcher.issue_is_open.assert_not_called()
    assert dispatcher.execution_name() == "execution-2"


def test_restarted_batch_for_closed_issue_runs_no_task(monkeypatch, tmp_path):
    """The trigger issue closed since admission: liveness restarts
    the batch anyway, and the authenticated batch completes the
    delivery as stale with no task effect."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    dispatcher, _delivery = _retry_dispatcher(monkeypatch)
    monkeypatch.setattr(main_mod.jobs, "execution_status",
                        Mock(return_value="Running"))
    assert main_mod._run_liveness(_config(tmp_path)) == 0
    dispatcher.start.assert_called_once()
    # The restarted batch runs authenticated: the closed issue is
    # absent from the open task list, so it completes as stale.
    monkeypatch.setattr(main_mod, "_init_spend", Mock())
    monkeypatch.setattr(main_mod, "spent_usd", lambda: 0.0)
    monkeypatch.setattr(main_mod, "list_task_issues", Mock(return_value=[]))
    monkeypatch.setattr(main_mod, "run_one_task", Mock(return_value=0))
    assert main_mod._run_batch(_config(tmp_path), Mock()) == 0
    main_mod.run_one_task.assert_not_called()
    assert dispatcher.store.pending() == []
    state, _ = dispatcher.store.get("owner")
    assert state["Phase"] == "idle"


def test_liveness_leaves_live_batch_alone_without_github_call(monkeypatch, tmp_path):
    """Phase running with a live execution: no Job starts, the run
    exits 0, and GitHub is never consulted."""
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    start = Mock(return_value="execution-1")
    dispatcher = Dispatcher(MemoryStore(), start, lambda _number: True)
    delivery = str(uuid4())
    assert dispatcher.admit(delivery, 42)
    assert dispatcher.start_current(delivery)
    assert dispatcher.claim(dispatcher.token(), "execution-1", 1) == [(delivery, 42)]
    start.reset_mock()
    dispatcher.issue_is_open = Mock(
        side_effect=JobError("could not verify whether issue #42 is open"))
    monkeypatch.setattr(main_mod, "build_dispatcher", Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod.jobs, "execution_status",
                        Mock(return_value="Running"))
    assert main_mod._run_liveness(_config(tmp_path)) == 0
    start.assert_not_called()
    dispatcher.issue_is_open.assert_not_called()
