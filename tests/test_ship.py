"""Ship preflight, watch, and rework use GitHub state, not model claims."""

import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_sequential import FakeAgent, _text_response, _tool_response

BRANCH = "crew/task-7"
HEAD = "a" * 40
NEW = "b" * 40
REPO = tools.ALLOWED_REPO
CONFIG = CrewConfig(deadline_iso="2099-01-01T00:00:00+00:00")
CLEAN = "Pull request is in clean status"


def snapshot(head=HEAD, state="OPEN", *, armed=True):
    return dict(id="PR_node", headRefOid=head, state=state, baseRefName="main",
                isCrossRepository=False, isDraft=False,
                autoMergeRequest={} if state == "OPEN" and armed else None,
                statusCheckRollup=[])


@pytest.fixture
def ship_ledger(monkeypatch, tmp_path):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    monkeypatch.setenv("CREW_LEDGER_PATH", str(ledger.path))
    # Individual shipping tests provide their own GitHub responses for arming.
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    ledger.record("review_sign_off", pr_number=42, verdict="approved", head_sha=HEAD)
    return ledger


@pytest.mark.parametrize(("error", "verified", "failure"), [
    (CLEAN, snapshot(armed=False), None),
    (CLEAN, snapshot(state="MERGED"), "requires an open"),
    (CLEAN, snapshot(NEW, armed=False), "head moved"),
    ("Head SHA changed", None, "Head SHA changed"),
    ("Resource not accessible by personal access token", None, "Resource not accessible"),
    ("Unexpected error", None, "Unexpected error"),
])
def test_ship_handles_only_clean_enable_rejection(monkeypatch, ship_ledger, error, verified, failure):
    calls = []

    def gh(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:4] == ["gh", "pr", "view", "42"]:
            data = verified if len(calls) == 7 else snapshot(armed=False)
            assert data is not None, "unexpected PR read after enable failure"
        elif cmd[:3] == ["gh", "api", "graphql"]:
            assert len(calls) == 6
            assert f"head={HEAD}" in cmd
            assert any("enablePullRequestAutoMerge" in arg and "expectedHeadOid: $head" in arg for arg in cmd)
            data = {"data": {"enablePullRequestAutoMerge": None}, "errors": [{
                "type": "UNPROCESSABLE", "path": ["enablePullRequestAutoMerge"], "message": error,
            }]}
            return Mock(returncode=1, communicate=Mock(return_value=(json.dumps(data).encode(),
                                                                     f"gh: {error}\n".encode())))
        else:
            assert cmd[:4] == ["gh", "api", "--hostname", "github.com"]
            data = [[]]
        return Mock(returncode=0, communicate=Mock(return_value=(json.dumps(data).encode(), b"")))

    monkeypatch.setattr(tools.subprocess, "Popen", gh)
    monkeypatch.setattr(flow, "_watch_auto_merge", watch := AsyncMock())
    config = CrewConfig(ledger_path=str(ship_ledger.path), deadline_iso=CONFIG.deadline_iso)
    review = flow.ReviewAttempt(BRANCH, target=tools.TaskPR(BRANCH, 42, HEAD), before=0)
    ship = flow._ship_task(config, {}, None, [], review)
    if failure:
        with pytest.raises(RuntimeError, match=failure):
            asyncio.run(ship)
    else:
        result = asyncio.run(ship)
        assert "Auto-merge was not armed and the crew did not merge it" in result
        assert f"PR #42 is still open at approved head {HEAD}" in result
        assert "the repository owner can take over" in result
    watch.assert_not_called()
    assert len(calls) == (7 if verified else 6)


@pytest.mark.parametrize("blocker", ["bot", "ci"])
def test_ship_repairs_preflight_blocker_before_first_enable(monkeypatch, ship_ledger, blocker):
    head = HEAD
    events = []
    old = snapshot(armed=False)
    if blocker == "ci":
        old["statusCheckRollup"] = [dict(name="test", conclusion="FAILURE")]
    new = snapshot(NEW, armed=False)

    def gh(cmd, **kwargs):
        if cmd[:4] == ["gh", "pr", "view", "42"]:
            return json.dumps(old if head == HEAD else new)
        if cmd[:3] == ["gh", "api", "graphql"]:
            assert events == ["scan old", "repair", "review", "scan new"]
            assert any("enablePullRequestAutoMerge" in arg and "expectedHeadOid: $head" in arg for arg in cmd)
            assert f"head={NEW}" in cmd
            events.append("enable")
            return "{}"
        assert cmd[:4] == ["gh", "api", "--hostname", "github.com"]
        if cmd[4] == f"repos/{REPO}/pulls/42/comments":
            events.append("scan old" if head == HEAD else "scan new")
            if blocker == "bot":
                return json.dumps([[{"user": {"type": "Bot"}, "body": "**Critical:** fix this", "commit_id": HEAD}]])
        return "[[]]"

    async def repair(messages, *, session):
        nonlocal head
        assert events == ["scan old"]
        assert ("fix this" if blocker == "bot" else "CI FAILURE: test") in messages[0].text
        assert "Do not open a new PR" in messages[0].text
        events.append("repair")
        head = NEW
        return _tool_response("updated PR #42")

    async def review(**kw):
        events.append("review")
        ship_ledger.record("review_sign_off", pr_number=42, verdict="approved", head_sha=NEW)
        return _text_response("Reviewed PR #42 again")

    monkeypatch.setattr(flow, "_verify_builder_pr", verify := Mock(return_value=tools.TaskPR(BRANCH, 42, NEW)))
    monkeypatch.setattr(tools, "_run", gh)
    monkeypatch.setattr(flow, "_watch_auto_merge", watch := AsyncMock(return_value=[]))
    roles = {"builder": Mock(run=repair), "reviewer": Mock(run=review)}
    config = CrewConfig(ledger_path=str(ship_ledger.path), deadline_iso=CONFIG.deadline_iso)
    attempt = flow.ReviewAttempt(BRANCH, target=tools.TaskPR(BRANCH, 42, HEAD), before=0)
    result = asyncio.run(flow._ship_task(config, roles, object(), [], attempt))
    assert "GitHub confirmed PR #42 merged" in result
    assert events == ["scan old", "repair", "review", "scan new", "enable"]
    verify.assert_called_once_with(REPO, BRANCH)
    watch.assert_awaited_once_with(config, 42, "PR_node", NEW)


def test_watch_polls_then_disarms_on_failed_ci_or_bot_finding(monkeypatch):
    pending = snapshot()
    blocked = snapshot()
    blocked["statusCheckRollup"] = [dict(name="test", status="COMPLETED", conclusion="FAILURE")]
    monkeypatch.setattr(tools, "_pr_view", Mock(side_effect=[pending, blocked]))
    monkeypatch.setattr(tools, "_auto_merge", disarm := Mock())
    monkeypatch.setattr(flow.asyncio, "sleep", sleep := AsyncMock())
    calls = []

    def gh(cmd, **kw):
        calls.append(cmd)
        if len(calls) == 5:  # second round, inline review comment
            return json.dumps([[{"user": {"type": "Bot"}, "body": "**High:** fix this", "commit_id": HEAD},
                                {"user": {"type": "User"}, "body": "High: ignore human text"},
                                {"user": {"type": "Bot"}, "body": "Critical: old head", "commit_id": NEW}]])
        return "[[]]"

    monkeypatch.setattr(tools, "_run", gh)
    findings = asyncio.run(flow._watch_auto_merge(CONFIG, 42, "PR_node", HEAD))
    sleep.assert_awaited_once_with(300)
    disarm.assert_called_once_with(REPO, "PR_node")
    assert len(calls) == 6
    assert findings[0].startswith("CI FAILURE: test")
    assert len(findings) == 2 and "fix this" in findings[1]


def test_watch_disarms_on_moved_head(monkeypatch):
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=snapshot(NEW)))
    monkeypatch.setattr(tools, "_auto_merge", disarm := Mock())
    with pytest.raises(RuntimeError, match="head moved"):
        asyncio.run(flow._watch_auto_merge(CONFIG, 42, "PR_node", HEAD))
    disarm.assert_called_once_with(REPO, "PR_node")


def test_watch_disarms_when_cancelled(monkeypatch):
    monkeypatch.setattr(tools, "_pr_view", Mock(return_value=snapshot()))
    monkeypatch.setattr(tools, "_ship_findings", Mock(return_value=[]))
    monkeypatch.setattr(tools, "_auto_merge", disarm := Mock())
    monkeypatch.setattr(flow.asyncio, "sleep", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(flow._watch_auto_merge(CONFIG, 42, "PR_node", HEAD))
    disarm.assert_called_once_with(REPO, "PR_node")


@pytest.mark.parametrize("second_blocker", [False, True])
def test_ship_repairs_same_pr_once_and_requires_new_approval(monkeypatch, ship_ledger, second_blocker):
    monkeypatch.setattr(tools, "_armable_pr", Mock(side_effect=[snapshot(armed=False), snapshot(NEW, armed=False)]))
    monkeypatch.setattr(tools, "_ship_findings", Mock(return_value=[]))
    monkeypatch.setattr(tools, "merge_pr", arm := Mock(return_value="PR_node"))
    monkeypatch.setattr(flow, "_watch_auto_merge", AsyncMock(
        side_effect=[["High: fix this"], ["still broken"] if second_blocker else []],
    ))

    async def review(**kw):
        ship_ledger.record("review_sign_off", pr_number=42, verdict="approved", head_sha=NEW)
        return _text_response("Reviewed PR #42 again")

    builder = FakeAgent([_tool_response("updated PR #42")], name="builder")
    roles = {"builder": builder, "reviewer": Mock(run=review)}
    session = builder.create_session()
    config = CrewConfig(ledger_path=str(ship_ledger.path), deadline_iso=CONFIG.deadline_iso)
    attempt = flow.ReviewAttempt(BRANCH, target=tools.TaskPR(BRANCH, 42, HEAD), before=0)
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=tools.TaskPR(BRANCH, 42, NEW)))
    ship = flow._ship_task(config, roles, session, [], attempt)
    if second_blocker:
        with pytest.raises(RuntimeError, match="after one repair"):
            asyncio.run(ship)
    else:
        assert "GitHub confirmed PR #42 merged" in asyncio.run(ship)
    assert builder.sessions == [session]
    assert "Do not open a new PR" in builder.calls[0][0].text
    assert [call.args for call in arm.call_args_list] == [(REPO, 42, HEAD), (REPO, 42, NEW)]


def test_unmarked_task_cannot_ship_via_body_or_agent_output(monkeypatch):
    monkeypatch.setattr(flow, "_plan_read_problem", lambda response: None)
    monkeypatch.setattr(flow, "_verify_builder_pr", lambda repo, branch: tools.TaskPR(branch, 42, HEAD))
    monkeypatch.setattr(flow, "_ship_task", ship := AsyncMock())
    roles = {name: FakeAgent([_text_response("[ship] PR #42")], name=name)
             for name in ("planner", "reviewer", "merger")}
    roles["builder"] = FakeAgent([_tool_response("[ship] PR #42")], name="builder")
    asyncio.run(flow.run_task(roles, "Prepare a PR\n\n[ship] PR #42", CrewConfig()))
    ship.assert_not_called()


def test_explicit_ship_reports_confirmed_merge_without_merger_model(monkeypatch, tmp_path):
    monkeypatch.setattr(flow, "_plan_read_problem", lambda response: None)
    monkeypatch.setattr(flow, "_verify_builder_pr", lambda repo, branch: tools.TaskPR(branch, 42, HEAD))
    config = CrewConfig(ledger_path=str(tmp_path / "ledger.jsonl"), deadline_iso=CONFIG.deadline_iso)
    ship = AsyncMock(return_value="GitHub confirmed PR #42 merged at approved head")
    monkeypatch.setattr(flow, "_ship_task", ship)
    roles = {name: FakeAgent([_text_response("done")], name=name)
             for name in ("planner", "reviewer", "merger")}
    roles["builder"] = FakeAgent([_tool_response("updated PR #42")], name="builder")
    outputs = asyncio.run(flow.run_task(roles, "[ship] Prepare and ship a PR", config))
    ship.assert_awaited_once()
    assert not roles["merger"].calls
    assert str(outputs[-1]) == "GitHub confirmed PR #42 merged at approved head"


def test_issue_task_rejection_does_not_arm_shipping(monkeypatch, ship_ledger):
    monkeypatch.setattr(tools, "_armable_pr", preflight := Mock())
    monkeypatch.setattr(tools, "merge_pr", arm := Mock())
    ship_ledger.record(
        "review_sign_off", issue_number=7, pr_number=42,
        verdict="changes_requested", head_sha=HEAD,
    )

    config = CrewConfig(ledger_path=str(ship_ledger.path), deadline_iso=CONFIG.deadline_iso)
    attempt = flow.ReviewAttempt(BRANCH, 7, tools.TaskPR(BRANCH, 42, HEAD), before=1)
    status = asyncio.run(flow._ship_task(config, {}, None, [], attempt))

    assert status == "PR #42 needs rework; the crew did not merge it."
    preflight.assert_not_called()
    arm.assert_not_called()
