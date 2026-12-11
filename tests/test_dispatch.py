"""Offline regression for admitting work while a batch hands off."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from threading import Barrier, Event, Lock
from unittest.mock import Mock
from uuid import uuid4

import pytest
from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError

from crew.dispatch import Dispatcher as _Dispatcher, TableStore
from crew.feedback import task_generation


def Dispatcher(store, start, issue_is_open=lambda _: True):
    return _Dispatcher(store, start, issue_is_open)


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


def test_requeue_generation_not_duplicate_of_active_generation():
    """Issue #450: a requeue admitted while the older generation is
    active stays pending, and each generation settles on its own."""
    store = MemoryStore()
    start = Mock(return_value="execution-1")
    dispatch = Dispatcher(store, start)
    gen1 = task_generation("Do the thing\n\n")
    gen2 = task_generation("Do the other thing\n\n")
    first, second = str(uuid4()), str(uuid4())
    assert dispatch.admit(first, 42, gen1)
    assert dispatch.start_current(first)
    token = dispatch.token()
    assert dispatch.claim(token, "execution-1", 10) == [(first, 42)]
    # The requeue arrives while generation 1 is still active.
    assert dispatch.admit(second, 42, gen2)
    row, _ = store.get(second)
    assert row is not None and row["Done"] is False
    # Generation 1 settles on its own outcome; generation 2 stays pending.
    dispatch.complete(token, "execution-1", first)
    assert store.get(first)[0]["Done"]
    assert store.get(second)[0]["Done"] is False
    assert dispatch.finish(token, "execution-1")
    # The next batch claims generation 2 on its own.
    assert dispatch.claim(dispatch.token(), "execution-2", 10) == [(second, 42)]
    dispatch.complete(dispatch.token(), "execution-2", second)
    assert store.get(second)[0]["Done"]


def test_same_generation_redelivery_is_duplicate():
    """The same authorized text re-admitted is still a duplicate."""
    store = MemoryStore()
    dispatch = Dispatcher(store, Mock(return_value="execution-1"))
    gen = task_generation("Do the thing\n\n")
    first, duplicate = str(uuid4()), str(uuid4())
    assert dispatch.admit(first, 42, gen)
    assert dispatch.admit(duplicate, 42, gen)
    row, _ = store.get(duplicate)
    assert row["Done"] and row["Reason"] == "duplicate_issue"
    assert [row["RowKey"] for row in store.pending()] == [first]


def test_claim_takes_one_generation_per_issue_per_batch():
    """Two pending generations of one issue are not run in one batch:
    the oldest runs first, the newer waits for the next batch."""
    store = MemoryStore()
    start = Mock(return_value="execution-1")
    dispatch = Dispatcher(store, start)
    gen1 = task_generation("Do the thing\n\n")
    gen2 = task_generation("Do the other thing\n\n")
    first, second, other = str(uuid4()), str(uuid4()), str(uuid4())
    assert dispatch.admit(first, 42, gen1)
    assert dispatch.admit(second, 42, gen2)
    assert dispatch.admit(other, 43, gen1)
    assert dispatch.start_current(first)
    token = dispatch.token()
    assert dispatch.claim(token, "execution-1", 10) == [(first, 42), (other, 43)]
    dispatch.complete(token, "execution-1", first)
    dispatch.complete(token, "execution-1", other)
    assert dispatch.finish(token, "execution-1")
    assert dispatch.claim(dispatch.token(), "execution-2", 10) == [(second, 42)]


def test_duplicate_until_finish_but_fresh_delivery_after_release():
    store = MemoryStore()
    start = Mock(return_value="execution-1")
    dispatch = Dispatcher(store, start)
    first, duplicate, late, fresh = (str(uuid4()) for _ in range(4))
    assert dispatch.admit(first, 270)
    assert dispatch.admit(duplicate, 270)
    assert [row["RowKey"] for row in store.pending()] == [first]
    assert dispatch.start_current(first)
    token = dispatch.token()
    assert dispatch.claim(token, "execution-1", 10) == [(first, 270)]
    dispatch.complete(token, "execution-1", first)
    assert dispatch.admit(late, 270)
    for delivery in (duplicate, late):
        row, _ = store.get(delivery)
        assert row["Done"] and row["Reason"] == "duplicate_issue"
        assert not dispatch.start_current(delivery)
    assert dispatch.finish(token, "execution-1")
    start.assert_called_once()
    assert dispatch.admit(fresh, 270)
    assert dispatch.start_current(fresh)
    assert start.call_count == 2


@pytest.mark.parametrize("completed", [False, True])
def test_legacy_copies_do_not_resurface_at_handoff(completed):
    store = MemoryStore()
    dispatch = Dispatcher(store, Mock(return_value="execution-1"))
    first, legacy, other = (str(uuid4()) for _ in range(3))
    assert dispatch.admit(first, 41)
    assert dispatch.start_current(first)
    token = dispatch.token()
    assert dispatch.claim(token, "execution-1", 1) == [(first, 41)]
    assert dispatch.admit(other, 42)
    store.rows[legacy] = dict(store.rows[first], RowKey=legacy, Sequence=0)
    if completed:
        dispatch.complete(token, "execution-1", first)
    assert dispatch.finish(token, "execution-1")
    assert store.rows[legacy]["Reason"] == "duplicate_issue"
    expected = [(other, 42)] if completed else [(first, 41), (other, 42)]
    assert dispatch.claim(dispatch.token(), "execution-2", 10) == expected


def test_handoff_skips_closed_trigger_and_starts_next_open_issue():
    is_open = Mock(side_effect=lambda issue: issue != 42)
    dispatch = Dispatcher(MemoryStore(), Mock(return_value="execution-1"), is_open)
    first, closed, last = (str(uuid4()) for _ in range(3))
    assert dispatch.admit(first, 41)
    assert dispatch.start_current(first)
    token = dispatch.token()
    assert dispatch.claim(token, "execution-1", 1) == [(first, 41)]
    assert dispatch.admit(closed, 42)
    assert dispatch.admit(last, 43)
    dispatch.complete(token, "execution-1", first)
    assert dispatch.finish(token, "execution-1")
    # is_open was called once per admitted issue, in scan order: each
    # issue checked exactly once, none skipped or re-checked.
    assert is_open.call_args_list == [((41,), {}), ((42,), {}), ((43,), {})]
    assert dispatch.store.get(closed)[0]["Reason"] == "closed_issue"
    assert dispatch.claim(dispatch.token(), "execution-2", 1) == [(last, 43)]


def test_delayed_delivery_for_closed_issue_never_starts():
    start = Mock()
    dispatch = Dispatcher(MemoryStore(), start, Mock(return_value=False))
    delivery = str(uuid4())
    assert dispatch.admit(delivery, 41)
    assert not dispatch.start_current(delivery)
    start.assert_not_called()
    row, _ = dispatch.store.get(delivery)
    assert row["Done"] and row["Reason"] == "closed_issue"
    assert dispatch.token() is None


def test_unreadable_trigger_stays_pending_for_recovery():
    is_open = Mock(side_effect=[RuntimeError("GitHub unavailable"), True])
    start = Mock(return_value="execution-1")
    dispatch = Dispatcher(MemoryStore(), start, is_open)
    delivery = str(uuid4())
    assert dispatch.admit(delivery, 41)
    with pytest.raises(RuntimeError, match="GitHub unavailable"):
        dispatch.start_current(delivery)
    assert dispatch.store.get(delivery)[0]["Done"] is False
    start.assert_not_called()
    assert dispatch.recover(Mock())
    start.assert_called_once()


def test_admission_during_finish_is_covered():
    store = MemoryStore()
    start = Mock(return_value="execution-1")
    dispatch = Dispatcher(store, start)
    first, second = str(uuid4()), str(uuid4())
    assert dispatch.admit(first, 41)
    assert start.call_count == 0  # Admission never starts the Job.
    assert dispatch.start_current(first)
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
        dispatch.start_current(delivery)
    # A retry keeps the token: the next Job claims the same batch.
    assert dispatch.admit(delivery, 41)
    assert dispatch.start_current(delivery)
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


@pytest.mark.parametrize("second_issue", [41, 42])
def test_concurrent_admissions_start_once(second_issue):
    store = MemoryStore()
    barrier = Barrier(2, timeout=5)
    commit = store.commit

    def race(state, etag, **kwargs):
        if etag is None:
            barrier.wait()
        return commit(state, etag, **kwargs)

    store.commit = race
    entered, release = Event(), Event()

    def arm(_token):
        entered.set()
        assert release.wait(5)
        return "execution-1"

    start = Mock(side_effect=arm)
    dispatch = Dispatcher(store, start)
    first, second = str(uuid4()), str(uuid4())
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(dispatch.admit, first, 41)
        two = pool.submit(dispatch.admit, second, second_issue)
        assert one.result() and two.result()
        owner, _ = store.get("owner")
        trigger = owner["Trigger"]
        launch = pool.submit(dispatch.start_current, trigger)
        try:
            assert entered.wait(5)
            assert not dispatch.start_current(first)
            assert not dispatch.start_current(second)
            assert not dispatch.recover(Mock())  # Startup overlaps the ARM call.
        finally:
            release.set()
        assert launch.result()
    start.assert_called_once()
    assert sorted(row["Issue"] for row in store.pending()) == sorted({41, second_issue})


def test_recover_resets_terminal_batch_only():
    store = MemoryStore()
    start = Mock(return_value="execution-1")
    dispatch = Dispatcher(store, start)
    delivery = str(uuid4())
    assert dispatch.admit(delivery, 41)
    assert dispatch.start_current(delivery)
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
    start = Mock(side_effect=[TimeoutError, "execution-1"])
    dispatch = Dispatcher(store, start)
    delivery = str(uuid4())
    assert dispatch.admit(delivery, 41)
    status = Mock()
    with pytest.raises(TimeoutError):
        dispatch.recover(status)
    assert dispatch.recover(status)
    status.assert_not_called()
    assert start.call_args_list[0] == start.call_args_list[1]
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


def test_execution_name_recorded_when_job_claims_before_arm_response():
    store = MemoryStore()
    dispatch = Dispatcher(store, Mock(return_value="execution-1"))
    delivery = str(uuid4())
    assert dispatch.admit(delivery, 41)
    claimed = []

    def start(token):
        # The Job boots and claims while the ARM response is in flight.
        if not claimed:
            claimed.append(dispatch.claim(token, "execution-1", 1))
        return "execution-1"

    dispatch.start = start
    assert dispatch.start_current(delivery)
    assert claimed == [[(delivery, 41)]]
    # The name still lands, under the same conditional update, even
    # though the batch was already running when it arrived.
    assert dispatch.execution_name() == "execution-1"
    # Recovery can now find the running owner by that name.
    assert dispatch.recover(lambda name: "Failed")
    assert dispatch.claim(dispatch.token(), "execution-2", 1) == [(delivery, 41)]


def test_failed_start_records_no_name_when_job_claimed():
    store = MemoryStore()
    dispatch = Dispatcher(store, Mock(return_value="execution-1"))
    delivery = str(uuid4())
    assert dispatch.admit(delivery, 41)

    def start(token):
        assert dispatch.claim(token, "execution-1", 1) == [(delivery, 41)]
        raise TimeoutError("ARM call timed out")

    dispatch.start = start
    with pytest.raises(TimeoutError):
        dispatch.start_current(delivery)
    # No name exists to record: the batch still runs under the claimed
    # identity, and recovery leaves it alone.
    assert dispatch.execution_name() is None
    assert not dispatch.recover(lambda name: "Failed")


def test_record_execution_name_fills_empty_name_for_owner_only():
    store = MemoryStore()
    dispatch = Dispatcher(store, Mock(return_value="execution-1"))
    delivery = str(uuid4())
    assert dispatch.admit(delivery, 41)
    token = dispatch.token()
    assert dispatch.claim(token, "execution-9", 1) == [(delivery, 41)]
    assert dispatch.execution_name() is None
    assert dispatch.record_execution_name(token, "execution-9")
    assert dispatch.execution_name() == "execution-9"
    # A second fill is a no-op, and a different execution cannot
    # overwrite the recorded name.
    assert not dispatch.record_execution_name(token, "execution-9")
    assert not dispatch.record_execution_name(token, "execution-8")
    assert dispatch.execution_name() == "execution-9"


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
