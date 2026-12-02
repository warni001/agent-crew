"""Offline regression for admitting work while a batch hands off."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier, Lock
from unittest.mock import Mock
from uuid import uuid4

import pytest
from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError

from crew.dispatch import Dispatcher, TableStore


class MemoryStore:
    """Exercise the same compare-and-swap contract without Azure."""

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


def test_admission_during_finish_is_covered():
    store = MemoryStore()
    start = Mock(return_value="execution-1")
    dispatch = Dispatcher(store, start)
    first, second = str(uuid4()), str(uuid4())
    assert dispatch.admit(first, 41)
    assert start.call_count == 0  # Admission never starts the Job.
    assert dispatch.start_current()
    assert dispatch.execution_name() == "execution-1"
    token = start.call_args.args[0]
    assert dispatch.claim(token, "execution-1", 1) == [(first, 41)]
    dispatch.complete(token, "execution-1", first)
    read_pending = store.pending

    def admit_after_read():
        rows = read_pending()
        store.pending = read_pending
        assert dispatch.admit(second, 42)
        assert start.call_count == 1
        return rows

    # Finish observes an empty queue; admission wins before it commits idle.
    store.pending = admit_after_read
    assert dispatch.finish(token, "execution-1")
    successor = start.call_args.args[0]
    assert successor != token
    assert dispatch.claim(successor, "execution-2", 1) == [(second, 42)]


def test_failed_start_retries_with_same_token():
    start = Mock(side_effect=[TimeoutError, "execution-1"])
    dispatch = Dispatcher(MemoryStore(), start)
    delivery = str(uuid4())

    assert dispatch.admit(delivery, 41)
    assert start.call_count == 0  # Admission never starts the Job.
    with pytest.raises(TimeoutError):
        dispatch.start_current()
    # A retry keeps the token: the next Job claims the same batch.
    assert dispatch.admit(delivery, 41)
    assert dispatch.start_current()
    assert dispatch.admit(delivery, 41)
    [(first, _), (second, _)] = start.call_args_list
    assert first == second
    token, = first
    assert dispatch.claim(token, "execution-1", 1) == [(delivery, 41)]
    assert dispatch.claim(token, "execution-2", 1) is None
    dispatch.complete(token, "execution-1", delivery)
    assert dispatch.finish(token, "execution-1")
    assert dispatch.admit(delivery, 41)
    assert start.call_count == 2


def test_concurrent_admissions_start_once():
    store = MemoryStore()
    barrier = Barrier(2, timeout=5)
    commit = store.commit

    def race(state, etag, **kwargs):
        if etag is None:
            barrier.wait()
        return commit(state, etag, **kwargs)

    store.commit = race
    start = Mock(return_value="execution-1")
    dispatch = Dispatcher(store, start)
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(dispatch.admit, str(uuid4()), 41)
        two = pool.submit(dispatch.admit, str(uuid4()), 42)
        assert sorted([one.result(), two.result()]) == [True, True]
    assert start.call_count == 0  # Admission never starts the Job.
    assert dispatch.start_current()
    start.assert_called_once()
    assert not dispatch.start_current()
    assert {row["Issue"] for row in store.pending()} == {41, 42}


def test_recover_resets_terminal_batch_only():
    store = MemoryStore()
    start = Mock(return_value="execution-1")
    dispatch = Dispatcher(store, start)
    delivery = str(uuid4())
    assert dispatch.admit(delivery, 41)
    assert dispatch.start_current()
    assert not dispatch.recover(lambda name: "Running")
    token = start.call_args.args[0]
    assert dispatch.token() == token
    assert dispatch.execution_name() == "execution-1"
    assert dispatch.claim(token, "execution-1", 1) == [(delivery, 41)]
    assert not dispatch.recover(lambda name: "Running")
    assert dispatch.recover(lambda name: "Failed")
    # A reset batch is claimable again by the next Job.
    assert dispatch.claim(token, "execution-2", 1) == [(delivery, 41)]


def test_recover_starts_unconfirmed_and_retry_batches():
    store = MemoryStore()
    dispatch = Dispatcher(store, Mock(side_effect=TimeoutError))
    delivery = str(uuid4())
    assert dispatch.admit(delivery, 41)
    # No execution was ever confirmed: the start never completed.
    assert dispatch.recover(lambda name: "Failed")
    # A failed start leaves the batch in Phase retry, still startable.
    with pytest.raises(TimeoutError):
        dispatch.start_current()
    assert dispatch.recover(lambda name: "Failed")
    # Nothing to recover once the owner is idle.
    assert not Dispatcher(MemoryStore(), Mock()).recover(lambda name: "Failed")


def test_recover_leaves_claimed_batch_without_execution_name_alone():
    store = MemoryStore()
    dispatch = Dispatcher(store, Mock(return_value="execution-1"))
    delivery = str(uuid4())
    assert dispatch.admit(delivery, 41)
    token = dispatch.token()
    # The batch was claimed by a Job that started without a confirmed
    # ARM execution name (a liveness-started Job): it owns the batch,
    # and liveness cannot check a status for it, so it leaves it alone.
    assert dispatch.claim(token, "execution-9", 1) == [(delivery, 41)]
    assert dispatch.execution_name() is None
    assert not dispatch.recover(lambda name: "Failed")


@pytest.mark.parametrize("conflict", [409, 412])
def test_table_admission_conflict_requires_reread(conflict):
    client = Mock()
    error = HttpResponseError("transaction conflict")
    error.status_code = conflict
    client.submit_transaction.side_effect = error
    store = TableStore(client)
    owner = {"PartitionKey": "dispatch", "RowKey": "owner", "Phase": "starting"}
    delivery = {"PartitionKey": "dispatch", "RowKey": str(uuid4()), "Issue": 42, "Done": False}
    assert not store.commit(owner, "etag-1", create=delivery)
    [update, create] = client.submit_transaction.call_args.args[0]
    assert update[:2] == ("update", owner)
    assert update[2]["etag"] == "etag-1"
    assert update[2]["match_condition"] is MatchConditions.IfNotModified
    assert create == ("create", delivery)
