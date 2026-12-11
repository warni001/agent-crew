"""Batch stop precheck (issue #469).

_run_batch must check the credit/deadline stop before claiming and
before each delivery, mirroring _run_loop: a stopped batch is never
claimed, and a stop reached mid-batch halts the remaining deliveries.
A live batch is unaffected. All GitHub and Azure access is mocked;
no network.
"""

from __future__ import annotations

from unittest import mock
from uuid import uuid4

import pytest

from conftest import require_crew
from test_dispatch import MemoryStore

PROJECT_ENDPOINT = "https://foundry-gpt-vaxvu3c2.services.ai.azure.com/api/projects/crew"


def _open_issue(_number):
    return True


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


def _batch_dispatcher(dispatch_mod, monkeypatch, main_mod, *numbers):
    """A real Dispatcher on the in-memory store, one admitted delivery per issue."""
    store = MemoryStore()
    start = mock.Mock(side_effect=["execution-1", "execution-2"])
    dispatcher = dispatch_mod.Dispatcher(store, start, _open_issue)
    deliveries = {}
    for number in numbers:
        delivery = str(uuid4())
        assert dispatcher.admit(delivery, number)
        deliveries[number] = delivery
    assert dispatcher.start_current(deliveries[numbers[0]])
    start.reset_mock()
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    return dispatcher, deliveries


def _issue(number):
    task = f"Do the thing {number}"
    return {"number": number, "title": task, "body": "", "task": task}


def test_stopped_batch_is_not_claimed(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, _ = _batch_dispatcher(dispatch_mod, monkeypatch, main_mod, 42)
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[_issue(42)]))
    # Spend past the 95% stop line on the default $200 budget.
    monkeypatch.setattr(main_mod, "spent_usd", lambda: 195.0)
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_not_called()
    dispatcher.start.assert_not_called()
    assert dispatcher.store.pending() != []
    state, _ = dispatcher.store.get("owner")
    assert state["Phase"] == "accepted"


def test_passed_deadline_batch_is_not_claimed(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, _ = _batch_dispatcher(dispatch_mod, monkeypatch, main_mod, 42)
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[_issue(42)]))
    monkeypatch.setattr(main_mod, "spent_usd", lambda: 0.0)
    monkeypatch.setenv("CREW_DEADLINE", "2020-01-01T00:00:00Z")
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_not_called()
    assert dispatcher.store.pending() != []
    state, _ = dispatcher.store.get("owner")
    assert state["Phase"] == "accepted"


def test_stop_mid_batch_halts_remaining_deliveries(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, deliveries = _batch_dispatcher(dispatch_mod, monkeypatch, main_mod, 42, 43)
    monkeypatch.setattr(
        main_mod, "list_task_issues", mock.Mock(return_value=[_issue(42), _issue(43)])
    )
    # Live until the first delivery runs, stopped from then on.
    monkeypatch.setattr(
        main_mod, "spent_usd",
        lambda: 195.0 if main_mod.run_one_task.call_count else 0.0,
    )
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_called_once_with(
        mock.ANY, mock.ANY, "Do the thing 42", issue_number=42
    )
    pending = dispatcher.store.pending()
    assert [row["RowKey"] for row in pending] == [deliveries[43]]


def test_live_batch_is_unaffected(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, _ = _batch_dispatcher(dispatch_mod, monkeypatch, main_mod, 42, 43)
    monkeypatch.setattr(
        main_mod, "list_task_issues", mock.Mock(return_value=[_issue(42), _issue(43)])
    )
    monkeypatch.setattr(main_mod, "spent_usd", lambda: 0.0)
    assert main_mod.main(["--run-batch"]) == 0
    assert main_mod.run_one_task.call_count == 2
    assert dispatcher.store.pending() == []
    state, _ = dispatcher.store.get("owner")
    assert state["Phase"] == "idle"
