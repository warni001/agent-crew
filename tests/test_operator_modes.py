"""Operator modes: --run-batch claims a dispatch batch and runs it;
--liveness restarts a batch whose execution died. All GitHub and
Azure access is mocked; no network.
"""
from __future__ import annotations

from copy import deepcopy
from threading import Lock
from unittest import mock
from uuid import uuid4

import pytest

from conftest import require_crew

PROJECT_ENDPOINT = "https://foundry-gpt-vaxvu3c2.services.ai.azure.com/api/projects/crew"


class MemoryStore:
    """The same compare-and-swap contract as tests/test_dispatch.py,
    without Azure — duplicated here so this file stands alone."""

    def __init__(self):
        self.etag = None
        self.rows = {}
        self.lock = Lock()

    def get(self, key):
        with self.lock:
            return deepcopy(self.rows.get(key)), self.etag

    def commit(self, state, etag, *, create=None, complete=None):
        with self.lock:
            if self.etag != etag or (create and create["RowKey"] in self.rows):
                return False
            for row in (state, create, complete):
                if row is not None:
                    self.rows[row["RowKey"]] = deepcopy(row)
            self.etag = (self.etag or 0) + 1
            return True

    def pending(self):
        with self.lock:
            return [deepcopy(row) for row in self.rows.values() if row.get("Done") is False]


@pytest.fixture
def main_mod():
    return require_crew("__main__")


@pytest.fixture
def dispatch_mod():
    return require_crew("dispatch")


@pytest.fixture(autouse=True)
def endpoint_env(monkeypatch):
    """--run-batch validates the config, so the endpoint must be set."""
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", PROJECT_ENDPOINT)
    monkeypatch.setenv("KEY_VAULT_URL", "https://kv-example.vault.azure.net/")
    monkeypatch.setenv("GITHUB_TOKEN", "token")


@pytest.fixture(autouse=True)
def no_real_branch_setup(main_mod, monkeypatch):
    monkeypatch.setattr(main_mod, "ensure_task_branch", lambda branch, ledger_path: branch)
    monkeypatch.setattr(main_mod, "_init_spend", mock.Mock())
    monkeypatch.setattr(main_mod, "run_one_task", mock.Mock(return_value=0))
    monkeypatch.setattr(main_mod, "task_issue_runnable", mock.Mock(return_value=True))
    monkeypatch.setattr(main_mod, "reconcile_blocked_tasks", mock.Mock())


def _ledger(main_mod, monkeypatch):
    ledger = mock.Mock(spec=main_mod.TableLedger)
    monkeypatch.setattr(main_mod, "build_ledger", mock.Mock(return_value=ledger))
    return ledger


def _dispatcher(dispatch_mod, monkeypatch, main_mod):
    """A real Dispatcher on the in-memory store, with one admitted delivery."""
    store = MemoryStore()
    start = mock.Mock(return_value="execution-1")
    dispatcher = dispatch_mod.Dispatcher(store, start)
    delivery = str(uuid4())
    assert dispatcher.admit(delivery, 42)
    assert dispatcher.start_current()
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    return dispatcher, delivery


def test_run_batch_runs_claimed_tasks(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, delivery = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    issue = {"number": 42, "title": "Do the thing", "body": "", "task": "Do the thing"}
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[issue]))
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_called_once_with(
        mock.ANY, mock.ANY, "Do the thing", issue_number=42
    )
    assert dispatcher.store.pending() == []
    state, _ = dispatcher.store.get("owner")
    assert state["Phase"] == "idle"


def test_run_batch_idle_dispatcher_does_nothing(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher = dispatch_mod.Dispatcher(MemoryStore(), mock.Mock(return_value="execution-1"))
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_not_called()


def test_run_batch_completes_missing_issue(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, _ = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[]))
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_not_called()
    assert dispatcher.store.pending() == []


def test_run_batch_leaves_waiting_heartbeat_pending(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, _ = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    issue = {"number": 42, "title": "[heartbeat pr 1 until 2099-01-01T00:00:00Z] Wait",
             "body": "", "task": "[heartbeat pr 1 until 2099-01-01T00:00:00Z] Wait"}
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[issue]))
    monkeypatch.setattr(main_mod, "_heartbeat_task", mock.Mock(return_value=(None, True)))
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_not_called()
    assert len(dispatcher.store.pending()) == 1


def test_run_batch_runs_released_heartbeat(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, _ = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    issue = {"number": 42, "title": "[heartbeat pr 1 until 2099-01-01T00:00:00Z] Wait",
             "body": "", "task": "[heartbeat pr 1 until 2099-01-01T00:00:00Z] Wait"}
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[issue]))
    monkeypatch.setattr(
        main_mod, "_heartbeat_task",
        mock.Mock(return_value=("Do the thing\n\nObserved change", True)),
    )
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_called_once_with(
        mock.ANY, mock.ANY, issue["task"], issue_number=42,
        workflow_text="Do the thing\n\nObserved change",
    )
    assert dispatcher.store.pending() == []


def test_liveness_restarts_stuck_batch(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, _ = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    token = dispatcher.token()
    dispatcher.claim(token, "execution-1", 1)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod.jobs, "execution_status", mock.Mock(return_value="Failed"))
    monkeypatch.setattr(main_mod.jobs, "start_job", mock.Mock(return_value="execution-2"))
    assert main_mod.main(["--liveness"]) == 0
    main_mod.jobs.start_job.assert_called_once()


def test_liveness_leaves_live_batch_alone(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, _ = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    token = dispatcher.token()
    dispatcher.claim(token, "execution-1", 1)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod.jobs, "execution_status", mock.Mock(return_value="Running"))
    monkeypatch.setattr(main_mod.jobs, "start_job", mock.Mock(return_value="execution-2"))
    assert main_mod.main(["--liveness"]) == 0
    main_mod.jobs.start_job.assert_not_called()


def test_liveness_starts_unconfirmed_batch(main_mod, dispatch_mod, monkeypatch):
    """A batch in Phase starting with no confirmed execution gets a Job.

    The receiver died mid-start (or the start is in flight right
    now); either way a Job start is safe — only one execution can
    claim the token — and the ARM status is never consulted, because
    no execution exists to check.
    """
    _ledger(main_mod, monkeypatch)
    store = MemoryStore()
    dispatcher = dispatch_mod.Dispatcher(store, mock.Mock(return_value="execution-1"))
    assert dispatcher.admit(str(uuid4()), 42)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod.jobs, "execution_status", mock.Mock(return_value="Running"))
    monkeypatch.setattr(main_mod.jobs, "start_job", mock.Mock(return_value="execution-2"))
    assert main_mod.main(["--liveness"]) == 0
    main_mod.jobs.execution_status.assert_not_called()
    main_mod.jobs.start_job.assert_called_once()


def test_liveness_starts_retry_batch(main_mod, dispatch_mod, monkeypatch):
    """A batch in Phase retry after a failed start gets a Job."""
    _ledger(main_mod, monkeypatch)
    store = MemoryStore()
    dispatcher = dispatch_mod.Dispatcher(store, mock.Mock(side_effect=TimeoutError))
    assert dispatcher.admit(str(uuid4()), 42)
    with pytest.raises(TimeoutError):
        dispatcher.start_current()
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod.jobs, "execution_status", mock.Mock(return_value="Running"))
    monkeypatch.setattr(main_mod.jobs, "start_job", mock.Mock(return_value="execution-2"))
    assert main_mod.main(["--liveness"]) == 0
    main_mod.jobs.start_job.assert_called_once()


def test_liveness_fails_when_status_is_unreadable(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, _ = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    token = dispatcher.token()
    dispatcher.claim(token, "execution-1", 1)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(
        main_mod.jobs, "execution_status",
        mock.Mock(side_effect=main_mod.JobError("ARM unreachable")),
    )
    assert main_mod.main(["--liveness"]) == 1
