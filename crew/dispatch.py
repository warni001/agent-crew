"""Conditional Table admission and ownership for finite dispatch batches.

Admission records the delivery first; the Job start runs after, and
a failed start leaves the batch in Phase retry for the liveness run.
GitHub does not redeliver a failed delivery, so admission must never
depend on the start: a 202 means "recorded and due to run", not "a
Job started". The caller binds start(token) to an asynchronous Job
start. A retry can launch another execution with the same token, but
only one execution can claim it. Never treat elapsed time as evidence
of worker death.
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
    def __init__(self, store, start):
        self.store = store
        self.start = start

    def _state(self):
        state, etag = self.store.get("owner")
        return state or _row("owner", Phase="idle", Sequence=0), etag

    def admit(self, delivery, issue):
        """Record the delivery and return True. Never start the Job.

        A delivery is admitted the moment its row is committed (or
        was already recorded): the running batch hands off to it, or
        the next start claims it. The Job start runs after, in
        start_current, so a failed start cannot turn an admission
        into a rejection — GitHub does not redeliver, and the row is
        already safe. Raises on invalid input or a Table failure.
        """
        if str(UUID(delivery)) != delivery or type(issue) is not int or issue < 1:
            raise ValueError("expected a delivery UUID and positive issue number")
        while True:
            state, etag = self._state()
            saved, _ = self.store.get(delivery)
            if saved and saved["Issue"] != issue:
                raise ValueError("delivery identity already used for a different issue")
            if saved and saved["Done"]:
                return True
            create = None
            if not saved:
                state["Sequence"] += 1
                create = _row(delivery, Issue=issue, Done=False, Sequence=state["Sequence"])
            phase = state["Phase"]
            if saved and (phase == "accepted" and state.get("Trigger") == delivery
                          or phase == "running" and delivery in state["Batch"].split(",")):
                return True
            starting = phase in {"idle", "retry"}
            if starting:
                state.update(Phase="starting", Token=state["Token"] if phase == "retry" else uuid4().hex,
                             Trigger=state["Trigger"] if phase == "retry" else delivery)
            if create is None and not starting:
                # Already recorded; the running batch hands off to it.
                return True
            if self.store.commit(state, etag, create=create):
                return True

    def start_current(self):
        """Start the Job for the current starting batch, if any.

        Call only after admit. Returns True only when a Job start
        was confirmed. A failed start leaves the owner in Phase
        retry for the liveness run and raises out of here — the
        caller admits first, so the failure must not turn the
        admission into a rejection.
        """
        state, _ = self._state()
        if state.get("Phase") != "starting":
            return False
        return self._start(state["Token"])

    def _start(self, token):
        accepted = False
        execution = None
        try:
            # start returns the ARM execution name on a confirmed
            # start, and raises on an unconfirmed one (the owner is
            # left in Phase retry for the liveness run).
            execution = self.start(token)
            accepted = True
            return accepted
        finally:
            while True:
                state, etag = self._state()
                if state.get("Token") != token or state["Phase"] != "starting":
                    break  # The execution claimed while ARM was answering.
                state["Phase"] = "accepted" if accepted else "retry"
                if isinstance(execution, str) and execution:
                    # The ARM name, not the claim identity: the Job
                    # reads it back to claim, and the liveness run
                    # reads it to check the execution status.
                    state["ExecutionName"] = execution
                if self.store.commit(state, etag):
                    break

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

    def recover(self, execution_status):
        """Say whether a batch needs a Job start, resetting it first if it died.

        Returns True when the liveness run should start a Job. A batch
        needs one when its execution status is terminal (it is reset
        to Phase retry first), when it is already in Phase retry, or
        when it is in Phase starting with no confirmed execution — the
        start never completed. That last case needs no reset and no
        clock: a confirmed start always writes an execution name, so
        a starting batch without one has no execution, and a Job start
        is safe either way — only one execution can claim the token.
        A live or unreadable execution is never reset, and elapsed
        time is never evidence of death.
        """
        while True:
            state, etag = self._state()
            phase = state.get("Phase")
            if phase == "retry":
                return True
            if phase not in {"running", "starting"}:
                return False
            name = state.get("ExecutionName")
            if not isinstance(name, str) or not name:
                # Phase starting with no confirmed execution: the
                # start never completed, so no execution exists and a
                # Job start is safe — only one execution can claim
                # the token. Phase running without one means a Job
                # claimed it with its own identity, so that Job owns
                # the batch and liveness leaves it alone.
                return phase == "starting"
            if execution_status(name) not in {"Succeeded", "Failed"}:
                return False
            state["Phase"] = "retry"
            if self.store.commit(state, etag):
                return True

    def claim(self, token, execution, limit):
        if not token or not execution or type(limit) is not int or limit < 1:
            raise ValueError("expected a token, execution identity and positive batch size")
        while True:
            state, etag = self._state()
            if state.get("Token") != token or state["Phase"] not in {"starting", "accepted", "retry"}:
                return None
            rows = sorted(self.store.pending(), key=lambda row: row["Sequence"])
            # The accepted triggering delivery must be covered even if older
            # pending work exists. Remaining work stays eligible for handoff.
            rows.sort(key=lambda row: row["RowKey"] != state.get("Trigger"))
            batch = rows[:limit]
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

    def finish(self, token, execution):
        """Call only after flushing all task effects. Admit and release share CAS."""
        while True:
            state, etag = self._state()
            if not self._owned(state, token, execution):
                raise RuntimeError("execution no longer owns this batch")
            pending = min(self.store.pending(), key=lambda row: row["Sequence"], default=None)
            state = _row("owner", Phase="idle", Sequence=state["Sequence"])
            if pending:
                state.update(Phase="starting", Token=uuid4().hex, Trigger=pending["RowKey"])
            if self.store.commit(state, etag):
                return self._start(state["Token"]) if pending else True
