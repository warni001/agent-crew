"""Exercise rebase review and delivery with real Git history and offline GitHub I/O."""

import asyncio
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pytest_bdd import given, scenarios, then, when

from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_sequential import FakeAgent, _text_response

scenarios("features/perfunctory_rebase_review.feature")

BRANCH = "crew/task-7"
PR = 42
SOURCE = 7
SHIP = 8


@pytest.fixture
def case(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    monkeypatch.setenv("CREW_LEDGER_PATH", str(ledger.path))
    monkeypatch.setenv("REVIEWER_GITHUB_TOKEN", "offline-reviewer")
    return SimpleNamespace(ledger=ledger, comments=[], posts=[], inspected=[], armed=[])


def prepare_history(case, tmp_path, monkeypatch, *, changed):
    repo = tmp_path / "history"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()

    def commit(path, text):
        (repo / path).write_text(text, encoding="utf-8")
        git("add", path)
        git("-c", "user.name=Offline", "-c", "user.email=offline@example.test",
            "commit", "-m", path)
        return git("rev-parse", "HEAD")

    git("init", "-b", "main")
    base = commit("code.py", "value = 0\n")
    git("switch", "--detach", base)
    approved = commit("code.py", "value = 1\n")
    git("switch", "main")
    main = commit("upstream.txt", "change on main\n")
    git("switch", "--detach", main)
    case.head = commit("code.py", "value = 2\n" if changed else "value = 1\n")
    case.ledger.record("review_sign_off", pr_number=PR, issue_number=SOURCE,
                       verdict="approved", head_sha=approved)
    snapshot = dict(id="PR_node", headRefOid=case.head, headRefName=BRANCH,
                    baseRefOid=main, baseRefName="main", isCrossRepository=False,
                    state="OPEN", isDraft=False, mergeable="MERGEABLE", autoMergeRequest=None,
                    statusCheckRollup=[dict(name="tests", status="COMPLETED", conclusion="SUCCESS")],
                    title="Example", body="")
    original_run = tools._run

    def run(cmd, **kwargs):
        if cmd[0] == "git":
            # Keep the Git proof real; redirect only the network fetch to the fixture.
            url = f"https://github.com/{tools.ALLOWED_REPO}.git"
            return original_run([str(repo) if arg == url else arg for arg in cmd], **kwargs)
        if cmd[:3] == ["gh", "pr", "view"]:
            assert cmd[3] == str(PR)
            fields = cmd[-1].split(",")
            return json.dumps({key: snapshot[key] for key in fields})
        if f"repos/{tools.ALLOWED_REPO}/compare/{main}...{case.head}" in cmd:
            return git("diff", f"{main}...{case.head}")
        if "POST" in cmd:
            assert kwargs["review_token"] == "offline-reviewer"
            assert f"repos/{tools.ALLOWED_REPO}/pulls/{PR}/reviews" in cmd
            case.posts.append({arg.partition("=")[0]: arg.partition("=")[2]
                               for arg in cmd if "=" in arg})
            return ""
        if cmd[:3] == ["gh", "api", "graphql"]:
            assert f"head={case.head}" in cmd
            assert any("expectedHeadOid: $head" in arg for arg in cmd)
            case.armed.append(case.head)
            snapshot["state"] = "MERGED"
            return "{}"
        assert "--slurp" in cmd, cmd
        return "[[]]"

    monkeypatch.setattr(tools, "_run", run)


@given("an approved PR rebased onto main without content changes")
def unchanged(case, tmp_path, monkeypatch):
    prepare_history(case, tmp_path, monkeypatch, changed=False)


@given("an approved PR rebased onto main with one additional code change")
def changed(case, tmp_path, monkeypatch):
    prepare_history(case, tmp_path, monkeypatch, changed=True)


def run_task(case, task, issue, planner_reply):
    case.attempt = flow.ReviewAttempt(BRANCH, issue_number=issue)

    async def inspect(*, messages, session):
        diff = tools.read_pr(tools.ALLOWED_REPO, PR)
        case.inspected.append(diff)
        changed = "+value = 2" in diff
        tools.record_sign_off(PR, "changes_requested" if changed else "approved", case.head,
                              "Changed code" if changed else "Full review complete")
        return _text_response("Reviewed the diff")

    case.roles = Roles(planner=FakeAgent([_text_response(planner_reply)]),
                       builder=Mock(), reviewer=Mock(run=inspect))
    config = CrewConfig(ledger_path=str(case.ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    asyncio.run(flow.run_task(case.roles, task, config, review=case.attempt,
                              comment=lambda repo, issue, body: case.comments.append(body)))


class Roles(dict):
    def __init__(self, **roles):
        super().__init__(roles)
        self.open_builder = Mock(side_effect=AssertionError("unexpected builder sandbox"))


@when("the planner hands off the existing PR for verification")
def verify(case):
    run_task(case, "Finish existing work", SOURCE, f"Verify PR #{PR}")


@when("a separate issue requests rebase and merge of that PR")
def explicit_ship(case):
    run_task(case, f"Rebase and merge PR #{PR}", SHIP, "Files: []\nReview and ship.")


@then("the handoff identifies a rebase-only review without a new plan or builder run")
def handoff(case):
    assert any(src == "planner" and dst == "reviewer" and "rebase-only" in reason
               for src, dst, reason in case.attempt.transitions)
    assert any("rebase-only" in comment for comment in case.comments)
    assert not any(comment.startswith("## Plan") for comment in case.comments)
    no_build(case)


@then('a fresh approval says there is "no content to re-review" without a reviewer model call')
def fresh_approval(case):
    case.roles["reviewer"].create_session.assert_not_called()
    assert not case.inspected
    assert any(post["event"] == "APPROVE" and post["commit_id"] == case.head
               and "no content to re-review" in post["body"].lower() for post in case.posts)
    latest = case.ledger.sign_offs(PR)[-1]
    assert (latest["head_sha"], latest["issue_number"], latest["verdict"]) == (case.head, SHIP, "approved")
    assert case.attempt.merged


@then("the reviewer inspects the changed line and does not approve it as rebase-only")
def normal_review(case):
    assert any("+value = 2" in diff for diff in case.inspected)
    assert case.posts and all(post["event"] == "REQUEST_CHANGES" for post in case.posts)
    assert not case.armed


def no_build(case):
    case.roles.open_builder.assert_not_called()
    case.roles["builder"].run.assert_not_called()


@then("GitHub confirms the merge at the rebased head without a builder run")
def confirmed_merge(case):
    assert case.attempt.merged and case.head in case.armed
    assert any("no content to re-review" in post["body"].lower() for post in case.posts)
    no_build(case)
