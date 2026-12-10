"""State-driven routing (issue #417): pick the next agent from the
task's recorded state, not from sequence position.

Each state -> agent transition is explicit and named in TRANSITIONS;
pick_next_agent applies them in order. The router consults the table
where it reads the relevant state (today: the verification-request
branch, where an open PR is already verified). The rules are
deterministic and owned by the router — no manager agent.
"""

from __future__ import annotations

# One entry per state -> agent transition. "state" names the task
# state the transition responds to, never a "next" step in a
# sequence. The acceptance module pins exactly one test per entry.
TRANSITIONS: list[dict[str, str]] = [
    {
        "name": "no-open-pr-to-planner",
        "state": "no open PR on the task branch",
        "agent": "planner",
    },
    {
        "name": "open-pr-no-findings-to-reviewer",
        "state": "open PR on the task branch with no outstanding findings",
        "agent": "reviewer",
    },
    {
        "name": "reviewer-findings-to-planner",
        "state": "open PR on the task branch with outstanding reviewer findings",
        "agent": "planner",
    },
]


def pick_next_agent(task_state: dict) -> dict:
    """Pick the next agent from the task's recorded state.

    ``task_state`` carries the state the router can read: ``branch``,
    ``open_pr`` (an open PR exists on the task branch),
    ``review_verdict`` (the latest recorded verdict on it, if any),
    ``outstanding_findings`` (findings recorded against its current
    head), and ``ci_state`` (not routed on yet — no scenario
    exercises a CI value). The decision is a plain mapping: ``agent``,
    ``builder_invocations`` (builder runs this decision causes),
    ``findings`` (attached to the handoff), and ``purpose``.
    """
    findings = list(task_state.get("outstanding_findings") or [])
    if findings:
        return {
            "agent": "planner",
            "builder_invocations": 0,
            "findings": findings,
            "purpose": "re-plan with the recorded findings attached",
        }
    if task_state.get("open_pr"):
        return {
            "agent": "reviewer",
            "builder_invocations": 0,
            "findings": [],
            "purpose": "review the open PR",
        }
    return {
        "agent": "planner",
        "builder_invocations": 0,
        "findings": [],
        "purpose": "coding plan",
    }
