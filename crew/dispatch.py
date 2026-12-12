"""Conditional Table admission and ownership for finite dispatch batches.

Admission records the delivery first; the Job start runs after, and
a failed start leaves the batch in Phase retry for the liveness run.
GitHub does not redeliver a failed delivery, so admission must never
depend on the start: a 202 means "recorded", not "a Job started".
The caller binds start(token) to an asynchronous Job
start. A retry can launch another execution with the same token, but
only one execution can claim it. Never treat elapsed time as evidence
of worker death.

Work identity is the issue plus its authorized generation (the
digest of the task text): a requeue mints a new generation, and
deduplication only ever retires a delivery against the same issue
and the same generation. A new generation is never a duplicate of
an active older one, and a batch claims at most one generation of
an issue, so each generation settles on its own outcome.
"""
from __future__ import annotations

from uuid import UUID, uuid4

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure.data.tables import UpdateMode

_PARTITION = "dispatch"


class TableStore:
    """Both the dispatcher and delivery rows live in a single Table partition."""

    def __init__(self, client):
        self.client = client

    def get(self, key):
        try:
            row = self.client.get_entity(_PARTITION, key)
        except ResourceNotFoundError:
            return None, None
        return dict(row), row.metadata["etag"]

    def commit(self, state, etag, *, create=None, complete=None):
        if etag is None:
            operations = [("create", state)]
        else:
            conditional = dict(etag=etag, match_condition=MatchConditions.IfNotModified,
                               mode=UpdateMode.REPLACE)
            operations = [("update", state, conditional)]
        if create is not None:
            operations.append(("create", create))
        if complete is not None:
            # Every delivery mutation also changes the dispatcher ETag.
            operations.append(("update", complete, {"mode": UpdateMode.REPLACE}))
        try:
            self.client.submit_transaction(operations)
        except HttpResponseError as exc:
            if exc.status_code in (409, 412):
                return False
            raise
        return True

    def pending(self):
        # shortcut: scan the dispatch partition for pending rows; add a
        # pending-only index and a delivery retention policy if history grows.
        return self.client.query_entities(
            "PartitionKey eq @partition and Done eq false", parameters={"partition": _PARTITION},
        )


def _row(key, **fields):
    return dict(PartitionKey=_PARTITION, RowKey=key, **fields)


class Dispatcher:
    def __init__(self, store, start, issue_is_open):
        self.store = store
        self.start = start
        self.issue_is_open = issue_is_open

    def _state(self):
        state, etag = self.store.get("owner")
        return state or _row("owner", Phase="idle", Sequence=0), etag

    def admit(self, delivery, issue, generation=None):
        """Record the delivery and return True. Never start the Job.

        A delivery is admitted the moment its row is committed (or
        was already recorded): the running batch hands off to it, or
        the next start claims it. The Job start runs after, in
        start_current, so a failed start cannot turn an admission
        into a rejection — GitHub does not redeliver, and the row is
        already safe. Raises on invalid input or a Table failure.

        `generation` is the digest of the authorized task text. A
        delivery is a duplicate only of another delivery for the
        same issue with the same generation: a requeue (changed text)
        mints a new generation that stays pending even while the
        older generation is active. A caller that does not know the
        generation passes None, which matches only other
        generation-less rows, as before.
        """
        if str(UUID(delivery)) != delivery or type(issue) is not int or issue < 1:
            raise ValueError("expected a delivery UUID and positive issue number")
        if generation is not None and (type(generation) is not str or not generation):
            raise ValueError("expected a generation digest string or None")
        while True:
            state, etag = self._state()
            saved, _ = self.store.get(delivery)
            if saved and saved["Issue"] != issue:
                raise ValueError("delivery identity already used for a different issue")
            if saved:
                return True
            duplicate = any(
                row["Issue"] == issue and row.get("Generation") == generation
                for row in self.store.pending()
            ) or any(
                row["Issue"] == issue and row.get("Generation") == generation
                for row in self._batch_rows(state)
            )
            state["Sequence"] += 1
            create = _row(delivery, Issue=issue, Done=duplicate, Sequence=state["Sequence"])
            if generation is not None:
                create["Generation"] = generation
            if duplicate:
                create["Reason"] = "duplicate_issue"
            elif state["Phase"] == "idle":
                state.update(Phase="starting", Token=uuid4().hex, Trigger=delivery)
            if self.store.commit(state, etag, create=create):
                return True

    def _batch_rows(self, state):
        return [self.store.get(key)[0] for key in filter(None, state.get("Batch", "").split(","))]

    def _pending(self, state):
        """Return canonical rows and the first legacy duplicate to retire under CAS."""
        claimed = self._batch_rows(state)
        seen = {(row["Issue"], row.get("Generation")) for row in claimed
                if row["Done"] and row.get("Reason") != "duplicate_issue"}
        priority = {row["RowKey"] for row in claimed}
        rows = sorted(self.store.pending(), key=lambda row: (
            row["RowKey"] not in priority, row["RowKey"] != state.get("Trigger"), row["Sequence"],
        ))
        for row in rows:
            if (row["Issue"], row.get("Generation")) in seen:
                return None, dict(row, Done=True, Reason="duplicate_issue")
            seen.add((row["Issue"], row.get("Generation")))
        return rows, None

    def start_current(self, delivery):
        """Only the pending triggering delivery can request a normal start."""
        state, _ = self._state()
        if state.get("Trigger") != delivery:
            return False
        return self._launch(state["Token"], {"starting", "retry"}, delivery=delivery)

    def _launch(self, token, phases, *, reservation=None, delivery=None,
                check_issue=True):
        while True:
            state, etag = self._state()
            if state.get("Token") != token or state["Phase"] not in phases:
                return False
            if state["Phase"] == "launching" and state.get("Reservation") != reservation:
                return False
            if delivery is not None:
                row, _ = self.store.get(delivery)
                if state.get("Trigger") != delivery or not row or row["Done"]:
                    return False
            rows, duplicate = self._pending(state)
            if duplicate:
                self.store.commit(state, etag, complete=duplicate)
                continue
            if not rows:
                if self.store.commit(_row("owner", Phase="idle", Sequence=state["Sequence"]), etag):
                    return False
                continue
            trigger = rows[0]
            if check_issue and not self.issue_is_open(trigger["Issue"]):
                if self.store.commit(state, etag, complete=dict(trigger, Done=True, Reason="closed_issue")):
                    delivery = None  # This caller may check the next candidate in the same batch.
                continue
            attempt = uuid4().hex
            state.update(Phase="launching", Trigger=trigger["RowKey"], Reservation=attempt)
            state.pop("ExecutionName", None)
            if self.store.commit(state, etag):
                return self._start(token, attempt)

    def _start(self, token, attempt):
        execution = None
        try:
            execution = self.start(token)
            return True
        finally:
            while True:
                state, etag = self._state()
                if state.get("Token") != token or state.get("Reservation") != attempt:
                    break
                if state["Phase"] == "launching":
                    state["Phase"] = "accepted" if execution else "retry"
                    if execution:
                        state["ExecutionName"] = execution
                elif state["Phase"] == "running" and execution:
                    # The Job claimed before the ARM response returned.
                    # The batch already runs, so the phase stays — but
                    # recovery needs the ARM execution name, so record
                    # it under the same conditional update.
                    state["ExecutionName"] = execution
                else:
                    break
                if self.store.commit(state, etag):
                    break

    def record_execution_name(self, token, execution):
        """Reconcile the ARM execution name for a batch this execution owns.

        The launcher normally records it, but a launch whose ARM call
        timed out leaves no name: the Job knows its own name from
        CONTAINER_APP_JOB_EXECUTION_NAME, so it records it once it
        owns the batch. Only fills an empty name, under CAS. Never
        call with an invented identity — recovery queries ARM with
        this name, so a UUID here would break liveness.
        """
        while True:
            state, etag = self._state()
            if not self._owned(state, token, execution) or state.get("ExecutionName"):
                return False
            state["ExecutionName"] = execution
            if self.store.commit(state, etag):
                return True

    def execution_name(self):
        """The ARM execution name for the current batch, if one started."""
        state, _ = self._state()
        name = state.get("ExecutionName")
        return name if isinstance(name, str) and name else None

    def token(self):
        """The token for the current batch, if one was admitted."""
        state, _ = self._state()
        token = state.get("Token")
        return token if isinstance(token, str) and token else None

    def recover(self, execution_status, *, retry_unconfirmed=False,
                check_issue=True):
        """Recover through the same launch CAS used by admission and handoff.

        Only scheduled liveness can retry an unconfirmed launch reservation.
        The original ARM call may still succeed, but only one Job can claim
        the token. A running claim is never reset without a terminal status.

        Liveness passes check_issue=False: it deliberately carries no
        GitHub credential, so it restarts already-admitted work without
        asking whether the trigger issue is still open. That is safe
        because the authenticated batch rechecks eligibility before any
        task effect and completes a since-closed issue as stale.

        An idle owner with pending rows is a parked batch — a waiting
        heartbeat watch finish deliberately did not chain a Job for
        (issue #491), or work a crash left behind. This wake is its
        scheduled re-check: launch a batch for the pending rows.
        """
        while True:
            state, etag = self._state()
            phase = state["Phase"]
            if phase == "idle":
                rows, duplicate = self._pending(state)
                if duplicate:
                    self.store.commit(state, etag, complete=duplicate)
                    continue
                if not rows:
                    return False
                token = uuid4().hex
                parked = _row("owner", Phase="starting", Sequence=state["Sequence"],
                              Token=token, Trigger=rows[0]["RowKey"])
                if self.store.commit(parked, etag):
                    return self._launch(token, {"starting"},
                                        check_issue=check_issue)
                continue
            if phase in {"starting", "retry"}:
                return self._launch(state["Token"], {phase},
                                    check_issue=check_issue)
            if phase == "launching" and retry_unconfirmed:
                # shortcut: ARM has no idempotency key here; retry an ambiguous
                # reservation with the same token. Bind execution identity at
                # start if duplicate executions become an operational problem.
                return self._launch(state["Token"], {phase},
                                    reservation=state["Reservation"],
                                    check_issue=check_issue)
            if phase not in {"running", "accepted"}:
                return False
            name = state.get("ExecutionName")
            if not name or execution_status(name) not in {"Succeeded", "Failed"}:
                return False
            state["Phase"] = "retry"
            state.pop("ExecutionName", None)
            if self.store.commit(state, etag):
                return self._launch(state["Token"], {"retry"},
                                    check_issue=check_issue)

    def claim(self, token, execution, limit):
        if not token or not execution or type(limit) is not int or limit < 1:
            raise ValueError("expected a token, execution identity and positive batch size")
        while True:
            state, etag = self._state()
            if state.get("Token") != token or state["Phase"] not in {"starting", "launching", "accepted", "retry"}:
                return None
            rows, duplicate = self._pending(state)
            if duplicate:
                self.store.commit(state, etag, complete=duplicate)
                continue
            if not rows:
                if self.store.commit(_row("owner", Phase="idle", Sequence=state["Sequence"]), etag):
                    return None
                continue
            batch = []
            claimed_issues = set()
            for row in rows:
                # One generation of an issue per batch: the oldest
                # pending generation runs first, and a newer one waits
                # for the next batch, so each generation settles on
                # its own outcome instead of both running the current
                # text in one batch.
                if row["Issue"] in claimed_issues:
                    continue
                claimed_issues.add(row["Issue"])
                batch.append(row)
                if len(batch) == limit:
                    break
            state.update(Phase="running", Execution=execution,
                         Batch=",".join(row["RowKey"] for row in batch))
            if self.store.commit(state, etag):
                return [(row["RowKey"], row["Issue"]) for row in batch]

    @staticmethod
    def _owned(state, token, execution):
        return (state["Phase"] == "running" and state.get("Token") == token
                and state.get("Execution") == execution)

    def complete(self, token, execution, delivery):
        while True:
            state, etag = self._state()
            if not self._owned(state, token, execution) or delivery not in state["Batch"].split(","):
                raise RuntimeError("delivery is not owned by this execution")
            row, _ = self.store.get(delivery)
            row["Done"] = True
            if self.store.commit(state, etag, complete=row):
                return

    def finish(self, token, execution, deferred=()):
        """Call only after flushing all task effects. Admit and release share CAS.

        `deferred` names pending deliveries that must not chain the
        next Job — waiting heartbeat watches (issue #491): the next
        Job would only re-check the same unreleased watch and hand
        off again. When only deferred rows remain, the owner goes
        idle with them still pending, and the next scheduled wake
        (liveness or reconcile, via recover) re-checks them. Other
        pending work still launches immediately, triggered by the
        first non-deferred row.
        """
        deferred = set(deferred)
        while True:
            state, etag = self._state()
            if not self._owned(state, token, execution):
                raise RuntimeError("execution no longer owns this batch")
            rows, duplicate = self._pending(state)
            if duplicate:
                self.store.commit(state, etag, complete=duplicate)
                continue
            launch = [row for row in rows if row["RowKey"] not in deferred]
            state = _row("owner", Phase="idle", Sequence=state["Sequence"])
            if launch:
                state.update(Phase="starting", Token=uuid4().hex, Trigger=launch[0]["RowKey"])
            if self.store.commit(state, etag):
                if launch:
                    self._launch(state["Token"], {"starting"})
                return True
