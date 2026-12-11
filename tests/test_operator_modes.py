"""Operator modes: --run-batch claims a dispatch batch and runs it;
--liveness restarts a batch whose execution died. All GitHub and
Azure access is mocked; no network.
"""
from __future__ import annotations

import hashlib
import hmac
import json
from http import HTTPStatus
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
    run_one_task = main_mod.run_one_task
    monkeypatch.setattr(main_mod, "run_one_task", mock.Mock(return_value=0))
    monkeypatch.setattr(main_mod, "task_issue_runnable", mock.Mock(return_value=True))
    monkeypatch.setattr(main_mod, "reconcile_blocked_tasks", mock.Mock())
    return run_one_task


def _ledger(main_mod, monkeypatch):
    ledger = mock.Mock(spec=main_mod.TableLedger)
    monkeypatch.setattr(main_mod, "build_ledger", mock.Mock(return_value=ledger))
    return ledger


def _dispatcher(dispatch_mod, monkeypatch, main_mod):
    """A real Dispatcher on the in-memory store, with one admitted delivery."""
    store = MemoryStore()
    start = mock.Mock(side_effect=["execution-1", "execution-2"])
    dispatcher = dispatch_mod.Dispatcher(store, start, _open_issue)
    delivery = str(uuid4())
    assert dispatcher.admit(delivery, 42)
    assert dispatcher.start_current(delivery)
    start.reset_mock()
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


def test_issue_270_signed_deliveries_start_one_attempt(
    main_mod, dispatch_mod, monkeypatch, no_real_branch_setup, tmp_path,
):
    from crew.webhook import handle_delivery

    config = main_mod.CrewConfig.from_env()
    ledger = main_mod.Ledger(tmp_path / "events.jsonl")
    dispatcher = _empty_dispatcher(dispatch_mod)
    issue = _reconcile_issue(number=270, task="Do the thing")
    monkeypatch.setattr(main_mod, "build_dispatcher", lambda _: dispatcher)
    monkeypatch.setattr(main_mod, "list_task_issues", lambda _: [issue])
    monkeypatch.setattr(main_mod, "run_one_task", no_real_branch_setup)
    monkeypatch.setattr(main_mod, "_settle_task_issue", mock.Mock())
    secret = "offline-key"

    def deliver(action):
        delivery = str(uuid4())
        body = json.dumps({
            "repository": {"full_name": config.repo}, "action": action,
            # A real payload carries the title and body: the generation
            # is the digest of that task text, so the webhook and the
            # reconcile path must agree on it.
            "issue": {"number": 270, "state": "open", "labels": [{"name": "crew-task"}],
                      "title": "Do the thing", "body": ""},
        }).encode()
        signature = "sha256=" + hmac.digest(secret.encode(), body, hashlib.sha256).hex()
        assert handle_delivery(
            body, signature=signature, event="issues", delivery=delivery, secret=secret,
            admit=dispatcher.admit, start=lambda: dispatcher.start_current(delivery),
        ) == HTTPStatus.ACCEPTED
        return delivery

    first = deliver("opened")
    duplicates = [deliver("labeled")]
    monkeypatch.setattr(main_mod.jobs, "execution_status", mock.Mock(return_value="Running"))
    assert main_mod._reconcile(config, ledger, dispatcher) == 0
    duplicates.append(main_mod._reconcile_delivery(config.repo, 270, issue["task"]))

    def stage_late_delivery(_config):
        # The real run has recorded task_started and still owns the issue.
        duplicates.append(deliver("edited"))
        raise RuntimeError("stop at the mocked model boundary")

    monkeypatch.setattr(main_mod, "build_roles", stage_late_delivery)
    assert main_mod._run_batch(config, ledger) == 0
    dispatcher.start.assert_called_once()
    assert issue["task"] in {
        row["task"] for row in ledger.entries() if row["event"] == "task_started"
    }
    assert dispatcher.store.get(first)[0]["Done"]
    # Three duplicate deliveries were staged — labeled, reconcile, edited
    # — so the loop below checks every dedup path.
    assert len(duplicates) == 3
    for delivery in duplicates:
        row, _ = dispatcher.store.get(delivery)
        assert row["Done"] and row["Reason"] == "duplicate_issue"


def test_run_batch_idle_dispatcher_does_nothing(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher = _empty_dispatcher(dispatch_mod)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_not_called()


def test_run_batch_stale_execution_exits_without_claiming(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, delivery = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    # Launched for an older batch: the recorded name belongs to the
    # current launch, so this execution must not claim it.
    monkeypatch.setenv("CONTAINER_APP_JOB_EXECUTION_NAME", "execution-2")
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_not_called()
    dispatcher.start.assert_not_called()
    assert dispatcher.store.pending() != []
    state, _ = dispatcher.store.get("owner")
    assert state["Phase"] == "accepted"
    assert state["ExecutionName"] == "execution-1"


def test_run_batch_claims_with_own_execution_name_when_none_recorded(
    main_mod, dispatch_mod, monkeypatch,
):
    _ledger(main_mod, monkeypatch)
    store = MemoryStore()
    dispatcher = dispatch_mod.Dispatcher(store, mock.Mock(return_value="execution-1"), _open_issue)
    delivery = str(uuid4())
    assert dispatcher.admit(delivery, 42)
    token = dispatcher.token()
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    issue = {"number": 42, "title": "Do the thing", "body": "", "task": "Do the thing"}
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[issue]))
    monkeypatch.setenv("CONTAINER_APP_JOB_EXECUTION_NAME", "execution-9")
    claims = []
    claim = dispatcher.claim

    def spy_claim(claim_token, execution, limit):
        claims.append((claim_token, execution))
        return claim(claim_token, execution, limit)

    dispatcher.claim = spy_claim
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_called_once()
    # Claims with its own ARM name, not an invented UUID, even though
    # no name was recorded for this batch yet.
    assert claims == [(token, "execution-9")]
    assert dispatcher.store.pending() == []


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
    assert main_mod.main(["--liveness"]) == 0
    dispatcher.start.assert_called_once_with(token)
    assert dispatcher.execution_name() == "execution-2"


def test_liveness_leaves_live_batch_alone(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher, _ = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    token = dispatcher.token()
    dispatcher.claim(token, "execution-1", 1)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod.jobs, "execution_status", mock.Mock(return_value="Running"))
    assert main_mod.main(["--liveness"]) == 0
    dispatcher.start.assert_not_called()


def test_liveness_starts_unconfirmed_batch(main_mod, dispatch_mod, monkeypatch):
    """A batch in Phase starting with no confirmed execution gets a Job.

    The receiver died mid-start (or the start is in flight right
    now); either way a Job start is safe — only one execution can
    claim the token — and the ARM status is never consulted, because
    no execution exists to check.
    """
    _ledger(main_mod, monkeypatch)
    store = MemoryStore()
    dispatcher = dispatch_mod.Dispatcher(store, mock.Mock(return_value="execution-2"), _open_issue)
    assert dispatcher.admit(str(uuid4()), 42)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod.jobs, "execution_status", mock.Mock(return_value="Running"))
    token = dispatcher.token()
    assert main_mod.main(["--liveness"]) == 0
    main_mod.jobs.execution_status.assert_not_called()
    dispatcher.start.assert_called_once_with(token)
    assert dispatcher.execution_name() == "execution-2"


def test_liveness_starts_retry_batch(main_mod, dispatch_mod, monkeypatch):
    """A batch in Phase retry after a failed start gets a Job."""
    _ledger(main_mod, monkeypatch)
    store = MemoryStore()
    dispatcher = dispatch_mod.Dispatcher(
        store, mock.Mock(side_effect=[TimeoutError, "execution-2"]), _open_issue,
    )
    delivery = str(uuid4())
    assert dispatcher.admit(delivery, 42)
    with pytest.raises(TimeoutError):
        dispatcher.start_current(delivery)
    dispatcher.start.reset_mock()
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod.jobs, "execution_status", mock.Mock(return_value="Running"))
    token = dispatcher.token()
    assert main_mod.main(["--liveness"]) == 0
    dispatcher.start.assert_called_once_with(token)
    assert dispatcher.execution_name() == "execution-2"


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


def _empty_dispatcher(dispatch_mod):
    """A real Dispatcher on an empty in-memory store."""
    return dispatch_mod.Dispatcher(MemoryStore(), mock.Mock(return_value="execution-1"), _open_issue)


def _finish_delivery(dispatcher, delivery):
    assert dispatcher.start_current(delivery)
    token = dispatcher.token()
    assert dispatcher.claim(token, "execution-1", 1) == [(delivery, 42)]
    dispatcher.complete(token, "execution-1", delivery)
    assert dispatcher.finish(token, "execution-1")
    dispatcher.start.reset_mock()


def _reconcile_issue(number=42, task="Do the thing\n\n"):
    return {"number": number, "title": "Do the thing", "body": "", "task": task}


def test_reconcile_admits_missing_issue(main_mod, dispatch_mod, monkeypatch):
    ledger = _ledger(main_mod, monkeypatch)
    dispatcher = _empty_dispatcher(dispatch_mod)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[_reconcile_issue()]))
    assert main_mod.main(["--reconcile"]) == 0
    delivery = main_mod._reconcile_delivery("warni001/agent-crew", 42, "Do the thing\n\n")
    row, _ = dispatcher.store.get(delivery)
    assert row is not None and row["Done"] is False
    dispatcher.start.assert_called_once()
    ledger.enqueue.assert_called_once()
    assert ledger.enqueue.call_args[0][0] == "reconcile_admit"
    assert ledger.enqueue.call_args[0][1]["issue_number"] == 42


def test_reconcile_restarts_stuck_batch_before_admitting_new(
    main_mod, dispatch_mod, monkeypatch
):
    """A stuck admitted batch is retried before any new issue is admitted.

    The startup-pull clears the queue first, so a stuck batch does
    not sit behind new work. Liveness is the backstop for a batch
    that sits fallow with no wake arriving within 30 minutes.
    """
    ledger = _ledger(main_mod, monkeypatch)
    dispatcher, _ = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    token = dispatcher.token()
    dispatcher.claim(token, "execution-1", 1)
    monkeypatch.setattr(main_mod.jobs, "execution_status", mock.Mock(return_value="Failed"))
    delivery = main_mod._reconcile_delivery("warni001/agent-crew", 43, "Do the thing\n\n")

    def list_after_restart(_repo):
        dispatcher.start.assert_called_once_with(token)
        assert dispatcher.store.get(delivery)[0] is None
        return [_reconcile_issue(number=43)]

    monkeypatch.setattr(main_mod, "list_task_issues", list_after_restart)
    assert main_mod.main(["--reconcile"]) == 0
    assert dispatcher.execution_name() == "execution-2"
    row, _ = dispatcher.store.get(delivery)
    assert row is not None and row["Done"] is False
    ledger.enqueue.assert_called_once()
    assert ledger.enqueue.call_args[0][0] == "reconcile_admit"


def test_reconcile_admits_new_when_stuck_restart_fails(main_mod, dispatch_mod, monkeypatch):
    """A failed stuck restart leaves the batch for liveness but does
    not block admitting new work, and does not fail the run — the
    batch is not this run's work, admitting new issues is."""
    ledger = _ledger(main_mod, monkeypatch)
    dispatcher, _ = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    token = dispatcher.token()
    dispatcher.claim(token, "execution-1", 1)
    monkeypatch.setattr(main_mod.jobs, "execution_status", mock.Mock(return_value="Failed"))
    dispatcher.start.side_effect = main_mod.JobError("ARM unreachable")
    monkeypatch.setattr(
        main_mod, "list_task_issues", mock.Mock(return_value=[_reconcile_issue(number=43)])
    )
    assert main_mod.main(["--reconcile"]) == 0
    dispatcher.start.assert_called_once_with(token)
    delivery = main_mod._reconcile_delivery("warni001/agent-crew", 43, "Do the thing\n\n")
    row, _ = dispatcher.store.get(delivery)
    assert row is not None and row["Done"] is False
    ledger.enqueue.assert_called_once()


def test_reconcile_skips_already_queued_issue(main_mod, dispatch_mod, monkeypatch):
    ledger = _ledger(main_mod, monkeypatch)
    dispatcher = _empty_dispatcher(dispatch_mod)
    delivery = main_mod._reconcile_delivery("warni001/agent-crew", 42, "Do the thing\n\n")
    assert dispatcher.admit(delivery, 42)
    assert dispatcher.start_current(delivery)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod.jobs, "execution_status", mock.Mock(return_value="Running"))
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[_reconcile_issue()]))
    assert main_mod.main(["--reconcile"]) == 0
    dispatcher.start.assert_called_once()
    ledger.enqueue.assert_not_called()


def test_reconcile_skips_done_delivery(main_mod, dispatch_mod, monkeypatch):
    ledger = _ledger(main_mod, monkeypatch)
    dispatcher = _empty_dispatcher(dispatch_mod)
    delivery = main_mod._reconcile_delivery("warni001/agent-crew", 42, "Do the thing\n\n")
    assert dispatcher.admit(delivery, 42)
    _finish_delivery(dispatcher, delivery)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[_reconcile_issue()]))
    assert main_mod.main(["--reconcile"]) == 0
    dispatcher.start.assert_not_called()
    ledger.enqueue.assert_not_called()


def test_reconcile_admits_requeued_text_as_new_delivery(main_mod, dispatch_mod, monkeypatch):
    ledger = _ledger(main_mod, monkeypatch)
    dispatcher = _empty_dispatcher(dispatch_mod)
    first = main_mod._reconcile_delivery("warni001/agent-crew", 42, "Do the thing\n\n")
    assert dispatcher.admit(first, 42)
    _finish_delivery(dispatcher, first)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(
        main_mod, "list_task_issues",
        mock.Mock(return_value=[_reconcile_issue(task="Do the other thing\n\n")]),
    )
    assert main_mod.main(["--reconcile"]) == 0
    second = main_mod._reconcile_delivery("warni001/agent-crew", 42, "Do the other thing\n\n")
    assert second != first
    row, _ = dispatcher.store.get(second)
    assert row is not None and row["Done"] is False
    dispatcher.start.assert_called_once()
    ledger.enqueue.assert_called_once()


def test_receiver_startup_pulls_open_issues(main_mod, dispatch_mod, monkeypatch):
    ledger = _ledger(main_mod, monkeypatch)
    dispatcher = _empty_dispatcher(dispatch_mod)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[_reconcile_issue()]))
    receiver_mod = require_crew("receiver")
    serve = mock.Mock()
    monkeypatch.setattr(receiver_mod, "serve", serve)
    assert main_mod.main(["--receiver"]) == 0
    # The startup-pull admitted the missing issue before serving.
    delivery = main_mod._reconcile_delivery("warni001/agent-crew", 42, "Do the thing\n\n")
    row, _ = dispatcher.store.get(delivery)
    assert row is not None and row["Done"] is False
    dispatcher.start.assert_called_once()
    ledger.enqueue.assert_called_once()
    assert ledger.enqueue.call_args[0][0] == "reconcile_admit"
    # Serve was called with the same dispatcher the pull used.
    serve.assert_called_once()
    assert serve.call_args[0][1] is dispatcher


def test_receiver_serves_when_startup_pull_fails(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher = _empty_dispatcher(dispatch_mod)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(side_effect=RuntimeError("gh down")))
    receiver_mod = require_crew("receiver")
    serve = mock.Mock()
    monkeypatch.setattr(receiver_mod, "serve", serve)
    assert main_mod.main(["--receiver"]) == 0
    # The pull failed, but the receiver still serves.
    serve.assert_called_once()
    dispatcher.start.assert_not_called()


def test_reconcile_returns_1_when_issue_list_fails(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher = _empty_dispatcher(dispatch_mod)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(side_effect=RuntimeError("gh down")))
    assert main_mod.main(["--reconcile"]) == 1
    dispatcher.start.assert_not_called()


def test_reconcile_returns_1_when_start_fails_but_admission_lands(main_mod, dispatch_mod, monkeypatch):
    _ledger(main_mod, monkeypatch)
    dispatcher = dispatch_mod.Dispatcher(
        MemoryStore(), mock.Mock(side_effect=main_mod.JobError("ARM unreachable")), _open_issue,
    )
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[_reconcile_issue()]))
    assert main_mod.main(["--reconcile"]) == 1
    delivery = main_mod._reconcile_delivery("warni001/agent-crew", 42, "Do the thing\n\n")
    row, _ = dispatcher.store.get(delivery)
    assert row is not None and row["Done"] is False


def test_reconcile_delivery_is_stable_and_text_sensitive(main_mod):
    from uuid import UUID

    first = main_mod._reconcile_delivery("warni001/agent-crew", 42, "Do the thing\n\n")
    again = main_mod._reconcile_delivery("warni001/agent-crew", 42, "Do the thing\n\n")
    assert first == again
    assert str(UUID(first)) == first
    assert (
        main_mod._reconcile_delivery("warni001/agent-crew", 42, "Do the other thing\n\n")
        != first
    )
    assert main_mod._reconcile_delivery("warni001/agent-crew", 43, "Do the thing\n\n") != first
