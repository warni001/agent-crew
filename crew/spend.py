"""Real spend tracking from API-reported token usage.

CountingChatClient records the usage reported by the Responses API
against the configured deployment in one process-wide tracker.

Rates in model_prices.json are USD per million tokens, not live catalog
quotes. Cache reads and writes are subsets of input tokens. Reasoning
tokens are a subset of output tokens — they are NOT added twice.

The tracker is deliberately small and dependency-free: it reads plain
mappings (the framework's UsageDetails is a dict), so it needs no
agent-framework import and is trivially testable offline.

Persistence: the running total lives in memory for stop decisions and
is written to the run ledger as `spend` events — every $5 crossed and
at the end of each task (see crew/__main__.py). On startup the tracker
restores from the last `spend` event, so a container restart loses at
most the spend since the last $5 milestone. CREW_BUDGET_SPENT_USD
remains as a manual starting offset for spend incurred before this
guard existed; restore takes the larger of the two.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any

from .config import CrewConfig
from .credit import stop_threshold_usd
from . import prices as _prices

# Read the bundled data next to the trusted runtime module, not from the task checkout.
_PRICE_TABLE_PATH = Path(__file__).with_name("model_prices.json")
_PRICE_TABLE = json.loads(_PRICE_TABLE_PATH.read_text(encoding="utf-8"))
_PRICES_USD_PER_MILLION = _PRICE_TABLE["usd_per_million_tokens"]
_ALIASES = _PRICE_TABLE["aliases"]

#: Deployments whose catalog lookup already failed in this process.
#: A miss is cached so an unpriced deployment does not re-fetch the
#: catalog (a ~1 minute paginated sweep) on every model call — the
#: middleware checks the price before each call. A process restart
#: retries the lookup. Cleared by reset_spend.
_UNPRICED: set[str] = set()


def _persist_prices() -> None:
    """Best-effort write of the in-memory table back to the file.

    A widened row is only useful to the next process if it lands in
    the file. In the container the filesystem is ephemeral, so the
    write may not survive a restart — the next process re-fetches
    then, which is correct, just slower. A write failure is ignored:
    the in-memory row is what the current run needs.
    """
    try:
        _PRICE_TABLE_PATH.write_text(
            json.dumps(_PRICE_TABLE, indent=2) + "\n", encoding="utf-8"
        )
    except OSError:
        pass

#: Ledger event carrying the cumulative total; restore reads the last one.
SPEND_EVENT = "spend"
#: Write a ledger event each time the total crosses another $5.
MILESTONE_USD = 5.0


class SpendLimitExceeded(RuntimeError):
    """Raised before a model call when the tracked total hit the stop line."""


class TaskLimitExceeded(Exception):
    """Stop the current attempt, not the crew."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class TaskTimeLimitExceeded(TaskLimitExceeded):
    def __init__(self) -> None:
        super().__init__("task_time_limit", "task time limit reached")


@dataclass
class _TaskLimits:
    cost_limit: float
    deadline: float
    spent: float = 0.0


_TASK_LIMITS: ContextVar[_TaskLimits | None] = ContextVar("task_limits", default=None)


@contextmanager
def task_limits(cost_usd: float, minutes: float):
    """Fresh limits for one attempt; leave cumulative spend untouched."""
    token = _TASK_LIMITS.set(_TaskLimits(cost_usd, monotonic() + minutes * 60))
    try:
        yield
    finally:
        _TASK_LIMITS.reset(token)


def remaining_task_seconds() -> float | None:
    limits = _TASK_LIMITS.get()
    if limits is None:
        return None
    remaining = limits.deadline - monotonic()
    if remaining <= 0:
        raise TaskTimeLimitExceeded()
    return remaining


def check_task_cost() -> None:
    limits = _TASK_LIMITS.get()
    if limits is not None and limits.spent >= limits.cost_limit:
        raise TaskLimitExceeded(
            "task_cost_limit",
            f"task spend ${limits.spent:.2f} reached the ${limits.cost_limit:.2f} limit",
        )


def deployment_prices(model: str | None) -> _prices.PriceRow:
    """Return the bundled USD-per-million rate row for a configured deployment.

    On a miss, the filter widens (issue #292): the deployment's rates
    are fetched from the Retail Prices catalog and added to the table
    (in memory, and persisted to model_prices.json best-effort), so
    selecting a new model does not error on a missing price. The
    fetch happens at most once per unknown deployment per process —
    the catalog sweep takes ~1 minute — and a deployment the catalog
    does not know still raises ValueError. An existing row is never
    overwritten by a fetch: the bundled rates are the authority for
    the deployments already in the table.
    """
    key = _ALIASES.get(model, model)
    try:
        return _PRICES_USD_PER_MILLION[key]
    except KeyError:
        pass
    if not isinstance(key, str) or not key.strip() or key in _UNPRICED:
        raise ValueError(f"No price for deployment {model!r}") from None
    row = _prices.fetch_deployment_rates(key)
    if row is None:
        _UNPRICED.add(key)
        raise ValueError(
            f"No price for deployment {model!r}: not in the bundled table "
            "and not found in the Foundry Models catalog"
        ) from None
    _PRICES_USD_PER_MILLION[key] = row
    _persist_prices()
    return row


def price_usd(model: str | None, usage: Mapping[str, Any] | None) -> float:
    """Dollars for one response's reported usage. None usage costs $0.

    usage keys (framework UsageDetails): input_token_count,
    cache_read_input_token_count, cache_creation_input_token_count,
    output_token_count. Missing counts are zero; reads are capped at
    total input, and writes at the input remaining after reads.
    """
    row = deployment_prices(model)
    if not usage:
        return 0.0
    total_in = int(usage.get("input_token_count") or 0)
    if "input_token_threshold" in row:
        # Luna uses ShortCo through 272,000 input tokens and LongCo for the entire call above it.
        prices = row["longco"] if total_in > row["input_token_threshold"] else row["shortco"]
    else:
        prices = row
    cached = int(usage.get("cache_read_input_token_count") or 0)
    cached = min(max(cached, 0), total_in)
    uncached = total_in - cached
    # shortcut: use reported writes only; reconcile with Azure billing if usage omits them.
    cache_writes = int(usage.get("cache_creation_input_token_count") or 0)
    cache_writes = min(max(cache_writes, 0), uncached)
    output = int(usage.get("output_token_count") or 0)
    return (
        (uncached - cache_writes) * prices["input"]
        + cached * prices["cached_input"]
        + cache_writes * prices["cache_write_input"]
        + output * prices["output"]
    ) / 1_000_000


class SpendTracker:
    """Accumulated spend for one crew process.

    Single process, no locking — same as the ledger (one writer).
    The client checks the global stop line before each request and
    the task cost limit both before and after each response.
    """

    def __init__(
        self,
        limit_usd: float = CrewConfig.budget_limit_usd,
        milestone_usd: float = MILESTONE_USD,
        on_milestone: Callable[[float, dict[str, Any]], None] | None = None,
    ) -> None:
        self.limit_usd = limit_usd
        self.milestone_usd = milestone_usd
        self.on_milestone = on_milestone
        self._total_usd = 0.0
        self._last_milestone_usd = 0.0
        self._tokens: dict[str, dict[str, int]] = {}
        # Per-role spend, alongside per-model: token counts plus the
        # dollars for that role's calls (issue #293). A role switch
        # to another model shows up here as a cost change in that
        # role's bucket, which is the evidence a model switch needs.
        # Like _tokens, this is per-process: reset() clears it and
        # restore() does not rebuild it, so a snapshot's by_role is
        # the current process's accumulation, not a lifetime total.
        self._by_role: dict[str, dict[str, int | float]] = {}

    def reset(
        self,
        starting_usd: float = 0.0,
        limit_usd: float | None = None,
        on_milestone: Callable[[float, dict[str, Any]], None] | None = None,
    ) -> None:
        """Zero the totals (tests, process start). Keeps the milestone hook unless replaced."""
        self._total_usd = max(0.0, float(starting_usd))
        self._last_milestone_usd = self._total_usd
        self._tokens = {}
        self._by_role = {}
        if limit_usd is not None:
            self.limit_usd = limit_usd
        if on_milestone is not None:
            self.on_milestone = on_milestone

    def record(
        self, model: str | None, usage: Mapping[str, Any] | None, role: str | None = None
    ) -> float:
        """Add one response's cost; return the new cumulative total.

        ``role`` is the name of the role that made the call
        (planner, builder, reviewer, merger, stall_diagnosis,
        failure_audit). A call with no role is attributed to
        "unknown" so every dollar is accounted for in by_role —
        unattributed spend stays visible instead of vanishing.
        """
        cost = price_usd(model, usage)
        if usage:
            key = _ALIASES.get(model or "", model or "unknown")
            entry = self._tokens.setdefault(
                key, {"input": 0, "cached": 0, "output": 0}
            )
            total_in = int(usage.get("input_token_count") or 0)
            cached = min(
                max(int(usage.get("cache_read_input_token_count") or 0), 0),
                total_in,
            )
            output = int(usage.get("output_token_count") or 0)
            entry["input"] += total_in - cached
            entry["cached"] += cached
            entry["output"] += output
            role_key = role.strip() if isinstance(role, str) and role.strip() else "unknown"
            role_entry = self._by_role.setdefault(
                role_key, {"input": 0, "cached": 0, "output": 0, "usd": 0.0}
            )
            role_entry["input"] += total_in - cached
            role_entry["cached"] += cached
            role_entry["output"] += output
            role_entry["usd"] += cost
        self._total_usd += cost
        limits = _TASK_LIMITS.get()
        if limits is not None:
            limits.spent += cost
        self._fire_milestones()
        return self._total_usd

    def _fire_milestones(self) -> None:
        """Call the milestone hook once per $5 crossed since the last one."""
        if self.on_milestone is None:
            return
        while self._total_usd - self._last_milestone_usd >= self.milestone_usd:
            self._last_milestone_usd += self.milestone_usd
            self.on_milestone(self._total_usd, self.snapshot())

    def total_usd(self) -> float:
        """Cumulative spend in dollars."""
        return self._total_usd

    def stop_threshold_usd(self) -> float:
        """Spend at or above this stops the crew (95% of the limit)."""
        return stop_threshold_usd(self.limit_usd)

    def should_stop(self) -> bool:
        """True when the tracked total reached the stop line."""
        return self._total_usd >= self.stop_threshold_usd()

    def snapshot(self) -> dict[str, Any]:
        """Ledger-friendly totals: dollars plus per-model and per-role counts.

        by_role carries each role's token counts plus its dollars,
        so a role's cost before and after a model switch is directly
        comparable. Both breakdowns are per-process (see record).
        """
        return {
            "usd": round(self._total_usd, 4),
            "by_model": {
                model: dict(counts) for model, counts in self._tokens.items()
            },
            "by_role": {
                role: {**counts, "usd": round(float(counts["usd"]), 4)}
                for role, counts in self._by_role.items()
            },
        }

    def restore(self, entries: list[dict[str, Any]]) -> float:
        """Restore the total from the last `spend` ledger event.

        Takes the larger of the current total and the last recorded
        cumulative total, so a manual starting offset is never lowered
        by a stale ledger. Returns the restored total.
        """
        for entry in reversed(entries):
            if entry.get("event") != SPEND_EVENT:
                continue
            recorded = entry.get("usd")
            if isinstance(recorded, (int, float)):
                self._total_usd = max(self._total_usd, float(recorded))
                self._last_milestone_usd = self._total_usd
                break
        return self._total_usd


# One process-wide tracker: the crew runs one loop in one process, and
# every client in the process reports into it. Tests reset it.
TRACKER = SpendTracker()


def record_usage(
    model: str | None, usage: Mapping[str, Any] | None, role: str | None = None
) -> float:
    """Add one response's cost to the process total; return the new total."""
    return TRACKER.record(model, usage, role=role)


def spent_usd() -> float:
    """Cumulative tracked spend in dollars."""
    return TRACKER.total_usd()


def reset_spend(
    starting_usd: float = 0.0,
    limit_usd: float = CrewConfig.budget_limit_usd,
    on_milestone: Callable[[float, dict[str, Any]], None] | None = None,
) -> None:
    """(Re)start tracking: seed from the manual offset, set the limit."""
    _UNPRICED.clear()
    TRACKER.reset(starting_usd, limit_usd, on_milestone)


def restore_spend(entries: list[dict[str, Any]]) -> float:
    """Restore the total from ledger `spend` events; return the total."""
    return TRACKER.restore(entries)


__all__ = [
    "SPEND_EVENT",
    "MILESTONE_USD",
    "SpendLimitExceeded",
    "SpendTracker",
    "TRACKER",
    "price_usd",
    "record_usage",
    "reset_spend",
    "restore_spend",
    "spent_usd",
]
