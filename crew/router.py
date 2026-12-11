"""State-driven routing (issue #417): pick the next agent from the
task's recorded state, not from sequence position.

Each state -> agent transition is explicit and named in TRANSITIONS;
pick_next_agent walks the table in order and returns the first
transition whose decide applies. The table is the single place the
mapping lives: a new transition is a new entry, never a new branch
in pick_next_agent. The router consults the table where it reads the
relevant state: at task entry, where the PR is discovered and
verified before the first model turn (issue #482, decision #454),
and in the verification-request branch, where an open PR is already
verified. The rules are deterministic and owned by the router — no
manager agent.
"""

from __future__ import annotations

from typing import Any

# One entry per state -> agent transition. "state" names the task
# state the transition responds to, never a "next" step in a
# sequence. "decide" carries the condition and the decision: it
# returns the decision mapping when the entry applies to the task
# state, else None. The acceptance module pins exactly one test per
# entry. Order matters: findings first, then the open PR, then the
# no-open-PR default.
TRANSITIONS: list[dict[str, Any]] = [
    {
        "name": "reviewer-findings-to-planner",
        "state": "open PR on the task branch with outstanding reviewer findings",
        "decide": lambda state: (
            {
                "agent": "planner",
                "builder_invocations": 0,
                "findings": list(state.get("outstanding_findings") or []),
                "purpose": "re-plan with the recorded findings attached",
            }
            if state.get("outstanding_findings")
            else None
        ),
    },
    {
        "name": "open-pr-no-findings-to-reviewer",
        "state": "open PR on the task branch with no outstanding findings",
        "decide": lambda state: (
            {
                "agent": "reviewer",
                "builder_invocations": 0,
                "findings": [],
                "purpose": "review the open PR",
            }
            if state.get("open_pr")
            else None
        ),
    },
    {
        "name": "no-open-pr-to-planner",
        "state": "no open PR on the task branch",
        "decide": lambda state: (
            {
                "agent": "planner",
                "builder_invocations": 0,
                "findings": [],
                "purpose": "coding plan",
            }
            if not state.get("open_pr")
            else None
        ),
    },
]


def pick_next_agent(task_state: dict) -> dict:
    """Pick the next agent from the task's recorded state.

    Walks TRANSITIONS in order and returns the first entry whose
    decide applies. ``task_state`` carries the state the router can
    read: ``branch``, ``open_pr`` (an open PR exists on the task
    branch), ``review_verdict`` (the latest recorded verdict on it,
    if any), ``outstanding_findings`` (findings recorded against its
    current head), and ``ci_state`` (not routed on yet — no scenario
    exercises a CI value). The decision is a plain mapping: ``agent``,
    ``builder_invocations`` (builder runs this decision causes),
    ``findings`` (attached to the handoff), and ``purpose``.
    """
    for transition in TRANSITIONS:
        decision = transition["decide"](task_state)
        if decision is not None:
            return decision
    # Unreachable: the entries cover every combination of findings
    # and open_pr, so one always applies.
    raise AssertionError(f"no transition matches task state {task_state!r}")
