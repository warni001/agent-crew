"""Waiting heartbeat watches do not chain Jobs (issue #491).

```gherkin
Feature: Waiting heartbeat watches do not chain Jobs (in Gherkin)
  Scenario: A waiting watch at finish launches no Job
    Given a batch whose only pending delivery is a waiting heartbeat watch
    When the batch finishes
    Then no new Job is launched
  Scenario: A released watch still runs on the next wake
    Given a heartbeat watch whose target has changed since the checkpoint
    When the next wake runs the batch
    Then the heartbeat task runs with the observed change
  Scenario: A timed-out watch still settles as stalled
    Given a heartbeat watch past its until time with no observed change
    When the batch runs
    Then the source is settled as stalled with the timeout reason
```

A waiting watch stays pending, but finishing its batch must not
launch the next Job immediately: that Job would only re-check the
same unreleased watch and hand off again, chaining container starts
until the watch releases or times out. The watch is re-checked on
the next scheduled wake instead — the liveness run (or a reconcile)
starts a batch for the pending delivery, and that batch runs a
released watch or settles a timed-out one as before.
"""

from unittest.mock import ANY, Mock
from uuid import uuid4

from crew import __main__ as main_mod
from crew.config import CrewConfig
from crew.dispatch import Dispatcher
from crew.ledger import Ledger
from test_dispatch import MemoryStore

_TITLE = "[heartbeat pr 1 until 2099-01-01T00:00:00Z] Wait"
_REAL_HEARTBEAT_TASK = main_mod._heartbeat_task
_ISSUE = {"number": 42, "title": _TITLE, "body": "", "task": _TITLE}


def _config(tmp_path):
    return CrewConfig(ledger_path=str(tmp_path / "ledger.jsonl"),
                      deadline_iso="2099-01-01T00:00:00Z")


def _waiting_batch(monkeypatch, tmp_path):
    """Run one batch whose only delivery is a waiting heartbeat.

    Returns (dispatcher, delivery, ledger) with the watch left
    pending and the start mock reset, so any later Job start is
    visible.
    """
    monkeypatch.delenv("CONTAINER_APP_JOB_EXECUTION_NAME", raising=False)
    start = Mock(side_effect=["execution-1", "execution-2", "execution-3"])
    dispatcher = Dispatcher(MemoryStore(), start, lambda _number: True)
    delivery = str(uuid4())
    assert dispatcher.admit(delivery, 42)
    assert dispatcher.start_current(delivery)
    start.reset_mock()
    ledger = Ledger(tmp_path / "ledger.jsonl")
    monkeypatch.setattr(main_mod, "build_dispatcher", Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod, "_init_spend", Mock())
    monkeypatch.setattr(main_mod, "spent_usd", lambda: 0.0)
    monkeypatch.setattr(main_mod, "list_task_issues", Mock(return_value=[_ISSUE]))
    monkeypatch.setattr(main_mod, "task_issue_runnable", Mock(return_value=True))
    monkeypatch.setattr(main_mod, "run_one_task", Mock(return_value=0))
    monkeypatch.setattr(main_mod, "_heartbeat_task", Mock(return_value=(None, True)))
    assert main_mod._run_batch(_config(tmp_path), ledger) == 0
    main_mod.run_one_task.assert_not_called()
    assert [row["RowKey"] for row in dispatcher.store.pending()] == [delivery]
    return dispatcher, delivery, ledger


def test_waiting_watch_at_finish_launches_no_job(monkeypatch, tmp_path):
    """The batch finishes with only the waiting watch pending: no
    new Job is launched, and the delivery stays pending."""
    dispatcher, _delivery, _ledger = _waiting_batch(monkeypatch, tmp_path)
    dispatcher.start.assert_not_called()
    state, _ = dispatcher.store.get("owner")
    assert state["Phase"] == "idle"


def test_released_watch_runs_on_next_wake(monkeypatch, tmp_path):
    """The next wake (liveness) starts a batch for the pending
    watch, and the released heartbeat task runs with the change."""
    dispatcher, _delivery, ledger = _waiting_batch(monkeypatch, tmp_path)
    dispatcher.start.assert_not_called()
    monkeypatch.setattr(main_mod.jobs, "execution_status",
                        Mock(return_value="Running"))
    assert main_mod._run_liveness(_config(tmp_path)) == 0
    dispatcher.start.assert_called_once()
    workflow = _TITLE + "\n\nObserved heartbeat change"
    monkeypatch.setattr(main_mod, "_heartbeat_task",
                        Mock(return_value=(workflow, True)))
    assert main_mod._run_batch(_config(tmp_path), ledger) == 0
    main_mod.run_one_task.assert_called_once_with(
        ANY, ledger, _TITLE, issue_number=42,
        workflow_text=workflow)
    assert dispatcher.store.pending() == []


def test_timed_out_watch_settles_as_stalled_on_next_wake(monkeypatch, tmp_path):
    """Past its until time with no observed change: the wake batch
    settles the source as stalled with the timeout reason and
    completes the delivery without running the task."""
    dispatcher, _delivery, ledger = _waiting_batch(monkeypatch, tmp_path)
    monkeypatch.setattr(main_mod.jobs, "execution_status",
                        Mock(return_value="Running"))
    assert main_mod._run_liveness(_config(tmp_path)) == 0
    dispatcher.start.assert_called_once()
    title = "[heartbeat pr 1 until 2000-01-01T00:00:00Z] Wait"
    issue = {"number": 42, "title": title, "body": "", "task": title}
    monkeypatch.setattr(main_mod, "list_task_issues", Mock(return_value=[issue]))
    # The real heartbeat check: deadline passed, no change observed.
    monkeypatch.setattr(main_mod, "_heartbeat_task", _REAL_HEARTBEAT_TASK)
    settle = Mock()
    monkeypatch.setattr(main_mod, "settle_heartbeat_stall", settle)
    # Settled as stalled: the issue is no longer runnable.
    monkeypatch.setattr(main_mod, "task_issue_runnable", Mock(return_value=False))
    assert main_mod._run_batch(_config(tmp_path), ledger) == 0
    settle.assert_called_once()
    assert settle.call_args.args[3] == "heartbeat_timeout"
    main_mod.run_one_task.assert_not_called()
    assert dispatcher.store.pending() == []


def test_waiting_watch_does_not_block_other_pending_work():
    """A waiting watch alongside other pending work: finish still
    launches the next Job, triggered by the other delivery."""
    start = Mock(return_value="execution-1")
    dispatcher = Dispatcher(MemoryStore(), start, lambda _number: True)
    waiting, other = str(uuid4()), str(uuid4())
    assert dispatcher.admit(waiting, 42)
    assert dispatcher.start_current(waiting)
    token = dispatcher.token()
    assert dispatcher.claim(token, "execution-1", 1) == [(waiting, 42)]
    assert dispatcher.admit(other, 43)
    start.reset_mock()
    assert dispatcher.finish(token, "execution-1", deferred={waiting})
    start.assert_called_once()
    state, _ = dispatcher.store.get("owner")
    assert state["Trigger"] == other
