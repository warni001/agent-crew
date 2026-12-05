"""Ship requests only arm auto-merge on the latest approved commit."""

import json
from unittest.mock import Mock

import pytest

from crew import tools
from crew.ledger import Ledger

REPO = tools.ALLOWED_REPO
HEAD = "a" * 40


@pytest.fixture
def ledger(monkeypatch, tmp_path):
    path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("CREW_LEDGER_PATH", str(path))
    return Ledger(path)


@pytest.mark.parametrize("already_mergeable", [False, True])
def test_arm_uses_only_enable_mutation_with_server_side_pin(monkeypatch, ledger, already_mergeable):
    ledger.record("review_sign_off", pr_number=42, verdict="approved", head_sha=HEAD)
    snapshot = dict(id="PR_node", headRefOid=HEAD, state="OPEN", baseRefName="main",
                    isCrossRepository=False, isDraft=False, autoMergeRequest=None,
                    mergeable="MERGEABLE", statusCheckRollup=[dict(name="test", conclusion="SUCCESS")],
                    mergeStateStatus="CLEAN" if already_mergeable else "BLOCKED")
    run = Mock(side_effect=[json.dumps(snapshot), RuntimeError("already mergeable")] if already_mergeable
               else [json.dumps(snapshot), '{}'])
    monkeypatch.setattr(tools, "_run", run)
    if already_mergeable:
        with pytest.raises(RuntimeError, match="already mergeable"):
            tools.merge_pr(REPO, 42, HEAD)
    else:
        assert tools.merge_pr(REPO, 42, HEAD) == "PR_node"
    read, write = [call.args[0] for call in run.call_args_list]
    assert read[:4] == ["gh", "pr", "view", "42"]
    assert write[:3] == ["gh", "api", "graphql"]
    assert any("enablePullRequestAutoMerge" in arg and "expectedHeadOid: $head" in arg for arg in write)
    assert f"head={HEAD}" in write


ENABLE = "enablePullRequestAutoMerge"
CLEAN = "Pull request is in clean status"


@pytest.mark.parametrize(("head", "errors", "eligible"), [
    pytest.param(HEAD, [dict(path=[ENABLE], message=CLEAN)], True, id="clean"),
    pytest.param(HEAD, [dict(path=[ENABLE], message=f"Pull request {CLEAN}")], True, id="doubled"),
    pytest.param(HEAD, [dict(path=[ENABLE], message="Head SHA changed")], False, id="head-changed"),
    pytest.param(HEAD, [dict(path=["otherOperation"], message=CLEAN)], False, id="wrong-path"),
    pytest.param(HEAD, [dict(path=[ENABLE], message=CLEAN), {}], False, id="multiple-errors"),
    pytest.param(HEAD, [dict(path=[ENABLE])], False, id="missing-message"),
    pytest.param(HEAD, [dict(path=[ENABLE], message=42)], False, id="non-string-message"),
    pytest.param(None, [dict(path=["disablePullRequestAutoMerge"], message=CLEAN)], False, id="disable"),
])
def test_auto_merge_classifies_clean_status_errors(monkeypatch, head, errors, eligible):
    failure = tools._CommandFailed("gh api graphql failed", json.dumps({"errors": errors}))
    monkeypatch.setattr(tools, "_run", Mock(side_effect=failure))

    with pytest.raises(tools.AutoMergeAlreadyEligible if eligible else tools._CommandFailed) as caught:
        tools._auto_merge(REPO, "PR_node", head)
    if eligible:
        assert str(caught.value) == errors[0]["message"]
        assert caught.value.__cause__ is failure
    else:
        assert caught.value is failure


@pytest.mark.parametrize(("mergeable", "checks", "reason"), [
    ("MERGEABLE", [dict(name="test", status="QUEUED")], "CI QUEUED: test"),
    ("MERGEABLE", [dict(name="test", conclusion="FAILURE")], "CI FAILURE: test"),
    ("MERGEABLE", [], "No CI checks reported yet"),
    ("UNKNOWN", [dict(name="test", conclusion="SUCCESS")], "not confirmed mergeability"),
    ("CONFLICTING", [dict(name="test", conclusion="SUCCESS")], "Merge conflict with main"),
])
def test_arm_refuses_non_green_fresh_snapshot(monkeypatch, ledger, mergeable, checks, reason):
    ledger.record("review_sign_off", pr_number=42, verdict="approved", head_sha=HEAD)
    snapshot = dict(id="PR_node", headRefOid=HEAD, state="OPEN", baseRefName="main",
                    isCrossRepository=False, isDraft=False, autoMergeRequest=None,
                    mergeable=mergeable, statusCheckRollup=checks)
    monkeypatch.setattr(tools, "_run", run := Mock(return_value=json.dumps(snapshot)))
    with pytest.raises(RuntimeError, match=reason):
        tools.merge_pr(REPO, 42, HEAD)
    run.assert_called_once()
    assert run.call_args.args[0][:4] == ["gh", "pr", "view", "42"]


def test_moved_head_refuses_to_arm(monkeypatch, ledger):
    ledger.record("review_sign_off", pr_number=42, verdict="approved", head_sha=HEAD)
    run = Mock(return_value=json.dumps({"headRefOid": "b" * 40}))
    monkeypatch.setattr(tools, "_run", run)
    with pytest.raises(RuntimeError, match="head moved"):
        tools.merge_pr(REPO, 42, HEAD)
    run.assert_called_once()


@pytest.mark.parametrize(("rows", "blocker"), [
    ([], "no reviewer sign-off recorded"),
    (None, "reviewer sign-off ledger is unreadable"),
    ([dict(pr_number=True, verdict="approved", head_sha=HEAD)], "no reviewer sign-off recorded"),
    ([dict(pr_number=1, verdict="approved")], "no valid head SHA"),
    ([dict(pr_number=1, verdict="approved", head_sha=HEAD),
      dict(pr_number=1, verdict="changes_requested", head_sha=HEAD)], "latest reviewer sign-off is not approved"),
])
def test_gate_refuses_missing_or_invalid_approval(ledger, mock_gh, rows, blocker):
    if rows is None:
        ledger.path.write_text("not JSON\n")
    else:
        for row in rows:
            ledger.record("review_sign_off", **row)
        ledger.record("review_sign_off", pr_number=2, verdict="approved", head_sha=HEAD)
    assert blocker in tools.check_review_sign_off(1)
    with pytest.raises(RuntimeError, match=blocker):
        tools.merge_pr(REPO, 1, HEAD)
    assert mock_gh == []
