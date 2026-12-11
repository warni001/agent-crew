"""Entry-state routing from verified PR state (issue #482, decision #454).

```gherkin
Feature: Entry-state routing from verified PR state
  Scenario: An open PR without findings goes through re-review with no build
    Given an open PR on the task branch with no applicable findings
    When the task starts
    Then the reviewer runs first, with zero builder invocations and zero worker starts
    And no planner turn runs before the review
  Scenario: No PR starts a coding plan
    Given no open PR on the task branch
    When the task starts
    Then the planner runs first for a coding plan
  Scenario: Current-head findings go to the planner with the findings attached
    Given an open PR on the task branch with findings recorded against its current head
    When the task starts
    Then the planner runs first with the findings as its input
    And no builder invocation happens before the re-plan
  Scenario: Findings authorize planning only where edits are allowed
    Given a no-edit ship request with current-head findings
    When the task starts
    Then the run never routes to a coding plan
  Scenario: A moved head never inherits approval
    Given a prior approval recorded against an old head, and the PR now at a new head
    When the task starts
    Then the run gets a full review, not the head-bound approval fast path
  Scenario: A different PR never inherits the route
    Given an open PR on a different branch, and none on the task branch
    When the task starts
    Then the planner runs first for a coding plan
  Scenario: An unavailable lookup never assumes nothing exists
    Given the PR lookup fails (gh error or ambiguous result)
    When the task starts
    Then the run stalls instead of starting a coding plan
    And no builder invocation happens
  Scenario: The docs contract states entry routing
    Given the decision on #454
    When this issue lands
    Then docs/architecture.md says the router consults verified PR state at entry
    And it no longer says the table is consulted in the verification-request branch only
```

At task entry, before the first model turn, the router discovers the
PR for the task branch with the scope-locked lookup and verifies it,
then routes from its recorded state — the same table the
verification-request branch consults. No open PR means planner-first,
as before; the entry lookup has three outcomes that stay distinct
(no PR, verified target, unavailable lookup).
"""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_plan_comments import _record_comments, _roles_with_merger
from test_routing import _approve, _plan
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response

BRANCH = "crew/task-7"
HEAD = "a" * 40
OLD_HEAD = "b" * 40
REPO = tools.ALLOWED_REPO
FINDINGS = "The PR is missing the header on the auditor skill."


def _snapshot(head=HEAD, *, branch=BRANCH, armed=False, base="c" * 40):
    """An open PR on `branch` at `head`, with a valid base — the
    fields `_verify_existing_pr`, `TaskPR.verify`, and
    `_rebase_only_base` read."""
    return dict(id="PR_node", headRefOid=head, state="OPEN", baseRefName="main",
                baseRefOid=base, isCrossRepository=False, isDraft=False,
                mergeable="MERGEABLE",
                autoMergeRequest={} if armed else None,
                headRefName=branch,
                statusCheckRollup=[dict(name="test", status="COMPLETED",
                                        conclusion="SUCCESS")])


def _setup(monkeypatch, tmp_path, sign_offs=()):
    """Ledger + config + attempt for a run on BRANCH, issue 7."""
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    for row in sign_offs:
        ledger.record("review_sign_off", pr_number=42, issue_number=7, **row)
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=_snapshot()))
    monkeypatch.setattr(flow, "spent_usd", lambda: 0.0)
    attempt = flow.ReviewAttempt(BRANCH, issue_number=7)
    return ledger, config, attempt


def _run(roles, task, config, review, comment=None):
    return asyncio.run(flow.run_task(roles, task, config, review=review, comment=comment))


def _merger_reply():
    reply = _text_response("merger did its part")
    reply.messages[-1].author_name = "merger"
    return reply


def test_open_pr_without_findings_goes_straight_to_reviewer(monkeypatch, tmp_path):
    """No applicable findings: the reviewer runs first, no planner
    turn, no builder invocation, no worker start — and no comment
    is posted at entry, because no planner turn ran."""
    ledger, config, attempt = _setup(monkeypatch, tmp_path, [
        {"verdict": "approved", "head_sha": HEAD},
    ])
    monkeypatch.setattr(tools, "list_open_prs",
                        Mock(return_value='[{"number":42}]'))
    planner = Mock()
    builder = Mock()
    comments = []

    async def review(messages, *, session):
        ledger.record("review_sign_off", pr_number=42, issue_number=7,
                      verdict="approved", head_sha=HEAD)
        return _text_response("review complete")

    roles = {"planner": planner, "builder": builder,
             "reviewer": Mock(run=review),
             "merger": FakeAgent([_merger_reply()], name="merger")}
    outputs = _run(roles, "[prepare] Give the auditor skill a Role header",
                   config, attempt,
                   comment=lambda repo, issue, body: comments.append(body))
    assert [name for name, _ in flow.agent_summaries(outputs)][0] == "reviewer"
    assert [name for name, _ in flow.agent_summaries(outputs)][-1] == "merger"
    planner.create_session.assert_not_called()
    planner.run.assert_not_called()
    builder.create_session.assert_not_called()
    builder.run.assert_not_called()
    assert flow.builder_tool_calls(outputs) is None
    assert ("start", "reviewer", "verification only: PR #42") in attempt.transitions
    assert comments == []


def test_no_pr_starts_a_coding_plan(monkeypatch, tmp_path):
    """No open PR on the task branch: planner-first, as before —
    and the lookup was scoped to the task branch."""
    ledger, config, attempt = _setup(monkeypatch, tmp_path)
    listed = Mock(return_value="[]")
    monkeypatch.setattr(tools, "list_open_prs", listed)
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(return_value=tools.TaskPR(BRANCH, 42, HEAD)))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    target = tools.TaskPR(BRANCH, 42, HEAD)
    planner = FakeAgent([_pair_response(_plan())], name="planner")
    builder = FakeAgent([_tool_response("pushed PR #42")], name="builder")
    roles = _roles_with_merger(planner, builder,
                               reviewer=Mock(run=_approve(ledger, target)))
    outputs = _run(roles, "[prepare] Give the auditor skill a Role header",
                   config, attempt)
    assert [name for name, _ in flow.agent_summaries(outputs)][0] == "planner"
    assert len(builder.calls) == 1
    assert not [t for t in attempt.transitions if t[0] == "start"]
    listed.assert_called_once_with(REPO, head=BRANCH)


def test_current_head_findings_go_to_planner_with_findings(monkeypatch, tmp_path):
    """Findings recorded against the verified head: the planner runs
    first with the findings as its input, and no builder invocation
    happens before the re-plan."""
    ledger, config, attempt = _setup(monkeypatch, tmp_path, [
        {"verdict": "changes_requested", "head_sha": HEAD, "notes": FINDINGS},
    ])
    monkeypatch.setattr(tools, "list_open_prs",
                        Mock(return_value='[{"number":42}]'))
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(return_value=tools.TaskPR(BRANCH, 42, HEAD)))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    target = tools.TaskPR(BRANCH, 42, HEAD)
    planner = FakeAgent([_pair_response(_plan())], name="planner")
    builder = FakeAgent([_tool_response("pushed PR #42")], name="builder")
    roles = _roles_with_merger(planner, builder,
                               reviewer=Mock(run=_approve(ledger, target)))
    posted, record = _record_comments()
    outputs = _run(roles, "[prepare] Give the auditor skill a Role header",
                   config, attempt, comment=record)
    assert len(planner.calls) == 1
    first_input = " ".join(
        c.text for m in planner.calls[0] for c in m.contents if c.type == "text")
    assert FINDINGS in first_input
    assert [name for name, _ in flow.agent_summaries(outputs)][0] == "planner"
    assert len(builder.calls) == 1
    assert ("planner", "planner", "recorded_findings: " + FINDINGS) in attempt.transitions
    assert any("## Plan 1 — amended plan after verification findings" in body
               for body in posted)


def test_no_edit_findings_never_route_to_a_coding_plan(monkeypatch, tmp_path):
    """A no-edit ship request with current-head findings: the run
    never routes to a coding plan — the plan stays Files: [] and no
    builder invocation happens. The explicit title path governs here;
    entry routing is skipped for it, so the lookup never runs."""
    ledger, config, attempt = _setup(monkeypatch, tmp_path, [
        {"verdict": "changes_requested", "head_sha": HEAD, "notes": FINDINGS},
    ])
    listed = Mock(return_value='[{"number":42}]')
    monkeypatch.setattr(tools, "list_open_prs", listed)
    monkeypatch.setattr(tools, "_run", Mock(return_value="[[]]"))
    monkeypatch.setattr(tools, "merge_pr", Mock(return_value="PR_node"))
    monkeypatch.setattr(flow, "_watch_auto_merge", AsyncMock(return_value=[]))
    target = tools.TaskPR(BRANCH, 42, HEAD)
    planner = FakeAgent(
        [_text_response("Files: []\nReview and ship the existing PR.")],
        name="planner")
    builder = Mock()

    async def review(messages, *, session):
        ledger.record("review_sign_off", pr_number=42, issue_number=7,
                      verdict="approved", head_sha=HEAD)
        return _text_response("approved")

    roles = {"planner": planner, "builder": builder,
             "reviewer": Mock(run=review), "merger": Mock()}
    posted, record = _record_comments()
    outputs = _run(roles, "Merge PR #42", config, attempt, comment=record)
    assert "GitHub confirmed PR #42 merged" in str(outputs[-1])
    builder.create_session.assert_not_called()
    builder.run.assert_not_called()
    assert any("Files: []" in body for body in posted)
    listed.assert_not_called()


def test_moved_head_gets_full_review_not_fast_path(monkeypatch, tmp_path):
    """A prior approval recorded against an old head, PR now at a new
    head: the run gets a full review, not the head-bound approval
    fast path — the git proof cannot be made, so the reviewer runs."""
    ledger, config, attempt = _setup(monkeypatch, tmp_path, [
        {"verdict": "approved", "head_sha": OLD_HEAD},
    ])
    monkeypatch.setattr(tools, "list_open_prs",
                        Mock(return_value='[{"number":42}]'))
    monkeypatch.setattr(tools, "_pr_view",
                        Mock(return_value=_snapshot(base="c" * 40)))
    monkeypatch.setattr(tools, "_run", Mock(return_value=""))
    planner = Mock()
    builder = Mock()
    calls = {"review": 0}

    async def review(messages, *, session):
        calls["review"] += 1
        ledger.record("review_sign_off", pr_number=42, issue_number=7,
                      verdict="approved", head_sha=HEAD)
        return _text_response("review complete")

    roles = {"planner": planner, "builder": builder,
             "reviewer": Mock(run=review),
             "merger": FakeAgent([_merger_reply()], name="merger")}
    outputs = _run(roles, "[prepare] Give the auditor skill a Role header",
                   config, attempt)
    assert calls["review"] == 1
    assert [name for name, _ in flow.agent_summaries(outputs)][0] == "reviewer"
    assert ("start", "reviewer", "verification only: PR #42") in attempt.transitions
    assert not [t for t in attempt.transitions if "rebase-only" in t[2]]
    planner.create_session.assert_not_called()
    builder.create_session.assert_not_called()


def test_different_pr_never_inherits_the_route(monkeypatch, tmp_path):
    """An open PR on a different branch, none on the task branch:
    the planner runs first for a coding plan — the lookup was
    scoped to the task branch, so the other PR is invisible."""
    ledger, config, attempt = _setup(monkeypatch, tmp_path)
    listed = Mock(return_value="[]")
    monkeypatch.setattr(tools, "list_open_prs", listed)
    monkeypatch.setattr(tools, "_pr_view", Mock(side_effect=AssertionError(
        "no PR to verify on this branch")))
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(return_value=tools.TaskPR(BRANCH, 42, HEAD)))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    target = tools.TaskPR(BRANCH, 42, HEAD)
    planner = FakeAgent([_pair_response(_plan())], name="planner")
    builder = FakeAgent([_tool_response("pushed PR #42")], name="builder")
    roles = _roles_with_merger(planner, builder,
                               reviewer=Mock(run=_approve(ledger, target)))
    outputs = _run(roles, "[prepare] Give the auditor skill a Role header",
                   config, attempt)
    assert [name for name, _ in flow.agent_summaries(outputs)][0] == "planner"
    listed.assert_called_once_with(REPO, head=BRANCH)


@pytest.mark.parametrize("prs", [
    pytest.param(RuntimeError("gh failed"), id="gh-error"),
    pytest.param('[{"number":42},{"number":43}]', id="ambiguous"),
])
def test_unavailable_lookup_stalls_without_planning(monkeypatch, tmp_path, prs):
    """The PR lookup fails (gh error or ambiguous result): the run
    stalls instead of starting a coding plan, and no builder
    invocation happens."""
    ledger, config, attempt = _setup(monkeypatch, tmp_path)
    if isinstance(prs, Exception):
        monkeypatch.setattr(tools, "list_open_prs", Mock(side_effect=prs))
    else:
        monkeypatch.setattr(tools, "list_open_prs", Mock(return_value=prs))
    planner = Mock()
    builder = Mock()
    roles = {"planner": planner, "builder": builder,
             "reviewer": Mock(), "merger": Mock()}
    with pytest.raises(flow.TaskStalled) as err:
        _run(roles, "[prepare] Give the auditor skill a Role header",
             config, attempt)
    assert err.value.reason == "pr_blocked"
    planner.create_session.assert_not_called()
    planner.run.assert_not_called()
    builder.create_session.assert_not_called()
    builder.run.assert_not_called()


def test_builder_final_text_is_none_without_a_previous_response():
    """Entry routing can send the reviewer first with no previous
    response (issue #482); the curated input must not carry a
    literal "None" as the builder's final text."""
    assert flow._builder_final_text(None) is None
