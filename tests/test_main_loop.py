"""Run loop: default task first, then the `crew-task` issue queue.

Contract (see docs/crew-instructions.md): with no task argument the crew
runs its default self-build task first (unless its done note stands
on #1), then polls open issues labelled `crew-task` every 60 seconds
and takes the oldest open one. GitHub state selects the work, not
audit history: a closed issue is done and is never re-read, and the
ledger is never asked whether work is done. A GitHub failure during
polling warns and retries instead of crashing the loop. All GitHub
access is mocked; no network.
"""

from __future__ import annotations

import json
from unittest import mock

import pytest

from conftest import require_crew

PROJECT_ENDPOINT = "https://foundry-gpt-vaxvu3c2.services.ai.azure.com/api/projects/crew"
ACCOUNT_ENDPOINT = "https://foundry-gpt-vaxvu3c2.cognitiveservices.azure.com/"


@pytest.fixture
def main_mod():
    return require_crew("__main__")


@pytest.fixture
def feedback_mod():
    return require_crew("feedback")


@pytest.fixture
def config_mod():
    return require_crew("config")


@pytest.fixture
def ledger_mod():
    return require_crew("ledger")


@pytest.fixture(autouse=True)
def no_real_branch_setup(main_mod, monkeypatch):
    """run_one_task sets up a real git branch by default; tests run
    in the repo checkout, so stub it to identity unless a test says
    otherwise — a real setup would create branches in the checkout
    and fetch from the network, breaking the no-network contract."""
    monkeypatch.setattr(main_mod, "ensure_task_branch", lambda branch, ledger_path: branch)
    target = require_crew("tools").TaskPR
    verify = target.verify
    monkeypatch.setattr(target, "verify", mock.Mock())
    monkeypatch.setattr(main_mod, "close_task_issue", mock.Mock())
    monkeypatch.setattr(main_mod, "settlement_note_posted", mock.Mock(return_value=False))
    monkeypatch.setattr(main_mod, "reconcile_blocked_tasks", mock.Mock())
    monkeypatch.setattr(main_mod, "task_issue_runnable", mock.Mock(return_value=True))
    return verify


def make_config(config_mod, **overrides):
    env = {
        "FOUNDRY_PROJECT_ENDPOINT": PROJECT_ENDPOINT,
        "KEY_VAULT_URL": "https://kv-example.vault.azure.net/",
        "GITHUB_TOKEN": "token",
    }
    env.update(overrides)
    return config_mod.CrewConfig.from_env(env=env)


def make_ledger(ledger_mod, tmp_path):
    return ledger_mod.Ledger(tmp_path / "ledger.jsonl")


def issue(number, title, body=""):
    task = f"{title}\n\n{body}" if body else title
    return {"number": number, "title": title, "body": body, "task": task}


# --- task_text / queue listing (feedback.py) ---


def test_task_text_joins_title_and_body(feedback_mod):
    assert feedback_mod.task_text("Fix X", "Details here") == "Fix X\n\nDetails here"


def test_task_text_title_only_when_no_body(feedback_mod):
    assert feedback_mod.task_text("Fix X", "") == "Fix X"


def test_list_task_issues_oldest_first(feedback_mod, monkeypatch):
    # gh returns newest first; the crew takes the oldest.
    labels = [{"name": "crew-task"}]
    payload = [
        {"number": 3, "title": "Third", "body": "", "labels": labels},
        {"number": 2, "title": "Second", "body": "b", "labels": labels},
    ]
    # Discovery pages through the REST issues endpoint (issue #489):
    # --paginate --slurp returns a list of pages.
    monkeypatch.setattr(feedback_mod, "_run", lambda *a, **k: json.dumps([payload]))
    rows = feedback_mod.list_task_issues("warni001/agent-crew")
    assert [r["number"] for r in rows] == [2, 3]
    assert rows[0]["task"] == "Second\n\nb"


def test_list_task_issues_ignores_unlabelled(feedback_mod, monkeypatch):
    # The label is filtered client-side (gh --label leans on GitHub's
    # search index, which can lag a newly labelled issue): an open
    # issue without the crew-task label is not a task.
    payload = [
        {"number": 5, "title": "No label", "body": "", "labels": []},
        {"number": 4, "title": "Task", "body": "", "labels": [{"name": "crew-task"}]},
    ]
    monkeypatch.setattr(feedback_mod, "_run", lambda *a, **k: json.dumps([payload]))
    rows = feedback_mod.list_task_issues("warni001/agent-crew")
    assert [r["number"] for r in rows] == [4]


def test_list_task_issues_rejects_other_repos(feedback_mod):
    with pytest.raises(ValueError):
        feedback_mod.list_task_issues("someone-else/other-repo")


# --- next_task selection (__main__.py) ---


def test_default_task_first(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: False)
    monkeypatch.setattr(main_mod, "list_task_issues", lambda repo: [])
    assert main_mod.next_task(config, ledger) == main_mod.DEFAULT_TASK


def test_default_task_skipped_when_done(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)
    queued = [issue(1, "Next job", "do it")]
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    monkeypatch.setattr(main_mod, "list_task_issues", lambda repo: queued)
    assert main_mod.next_task(config, ledger) == "Next job\n\ndo it"


def test_picks_oldest_open_issue(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)
    queued = [issue(1, "Old job"), issue(2, "New job")]
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    monkeypatch.setattr(main_mod, "list_task_issues", lambda repo: queued)
    assert main_mod.next_task(config, ledger) == "Old job"


@pytest.mark.parametrize("event", ["task_finished", "task_failed", "task_stalled"])
def test_open_issue_runs_despite_settled_ledger_record(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch, event,
):
    """GitHub state selects the work, not audit history: a settled
    ledger record does not hold an open issue. In production the
    issue is closed at settlement, so it never re-appears — but an
    open issue with the same text runs again (the accepted
    trade-off for dropping the settled read)."""
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)
    ledger.record(event, task="Broken job")
    queued = [issue(1, "Broken job")]
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    monkeypatch.setattr(main_mod, "list_task_issues", lambda repo: queued)
    assert main_mod.next_task(config, ledger) == "Broken job"


def test_none_when_queue_empty_and_default_done(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    monkeypatch.setattr(main_mod, "list_task_issues", lambda repo: [])
    assert main_mod.next_task(config, ledger) is None


def test_gh_failure_returns_none_not_crash(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)

    def boom(repo):
        raise RuntimeError("gh down")

    monkeypatch.setattr(main_mod, "default_task_done", boom)
    monkeypatch.setattr(main_mod, "list_task_issues", boom)
    assert main_mod.next_task(config, ledger) is None


def test_marker_lookup_failure_skips_default_task_only(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    """A failed #1 marker check skips DEFAULT_TASK for that poll
    without blocking numbered work."""
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)
    queued = [issue(1, "Next job", "do it")]
    monkeypatch.setattr(main_mod, "default_task_done", mock.Mock(side_effect=RuntimeError("gh down")))
    monkeypatch.setattr(main_mod, "list_task_issues", lambda repo: queued)
    assert main_mod.next_task(config, ledger) == "Next job\n\ndo it"


def test_batch_dedups_identical_text(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    """Deduplication is within a single batch only: two open issues
    with identical text start once per poll, never twice."""
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)
    queued = [issue(1, "Same"), issue(2, "Same"), issue(3, "Other")]
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    monkeypatch.setattr(main_mod, "list_task_issues", lambda repo: queued)
    batch = main_mod._poll_tasks(config, ledger, limit=2)
    assert [row["number"] for row in batch] == [1, 3]


def test_heartbeat_waits_without_using_a_start_slot(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)
    watched = issue(1, "[heartbeat pr 123 until 2099-01-01T18:00:00Z] Follow up")
    ordinary = issue(2, "Normal work")
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    monkeypatch.setattr(main_mod, "list_task_issues", lambda repo: [watched, ordinary])
    probe = mock.Mock(return_value={"state": "OPEN"})
    monkeypatch.setattr(main_mod, "heartbeat_snapshot", probe)
    assert main_mod.next_task_issue(config, ledger) == {"task": ordinary["task"], "number": 2}
    probe.assert_called_once_with(config.repo, "pr", 123)
    assert {"heartbeat_checkpoint", "heartbeat_poll"} <= {row["event"] for row in ledger.entries()}


@pytest.mark.parametrize("kind", ["pr", "deployment"])
def test_heartbeat_requires_verified_change_and_stays_released(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch, kind,
):
    tools = require_crew("tools")
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)
    prefix = f"[heartbeat {kind} 123 until 2099-01-01T18:00:00Z]"
    title = f"{prefix} Follow up"
    watched = [issue(42, title, "Details")]
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    monkeypatch.setattr(main_mod, "list_task_issues", lambda repo: watched)
    if kind == "pr":
        baseline = dict(number=123, state="OPEN", headRefOid="a" * 40, mergeable="UNKNOWN",
                        statusCheckRollup=[dict(name="test", status="IN_PROGRESS", conclusion="", detailsUrl="a"),
                                           dict(context="lint", state="SUCCESS")])
        unchanged = {**baseline, "statusCheckRollup": [baseline["statusCheckRollup"][1],
                     {**baseline["statusCheckRollup"][0], "detailsUrl": "b"}]}
        malformed = {**baseline, "statusCheckRollup": [{}]}
        changed = {**baseline, "mergeable": "MERGEABLE"}
        responses = [baseline, unchanged, malformed, RuntimeError("gh down"), changed]
    else:
        run = dict(id=123, path=".github/workflows/crew-image.yml", head_branch="main", event="push", run_attempt=1)
        deploy = dict(name="deploy", status="in_progress", conclusion=None, id=1)
        baseline = dict(total_count=1, jobs=[deploy])
        unchanged = dict(total_count=1, jobs=[dict(deploy, id=2)])
        changed = dict(total_count=1, jobs=[dict(deploy, status="completed", conclusion="success")])
        responses = [run, baseline, run, unchanged, dict(run, head_branch="topic"),
                     RuntimeError("gh down"), run, changed]
    responses = iter(responses)

    def read(cmd, *, timeout, raw_stdout):
        assert cmd[0] == "gh" and timeout < main_mod.POLL_SECONDS and raw_stdout
        assert any("123" in arg for arg in cmd)
        response = next(responses)
        if isinstance(response, Exception):
            raise response
        return json.dumps(response)

    monkeypatch.setattr(tools, "_run", probe := mock.Mock(side_effect=read))
    for _ in range(4):
        assert main_mod.next_task_issue(config, ledger) is None
    assert ledger.heartbeat_checkpoint(42, prefix)["phase"] == "waiting"
    # Service the watch even when self-build has already filled the batch.
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: False)
    assert main_mod.next_task_issue(config, ledger)["number"] is None
    assert ledger.heartbeat_checkpoint(42, prefix)["phase"] == "released"
    # One audit write per exercised poll: reject missing or duplicate writes.
    assert sum(row["event"] == "heartbeat_poll" for row in ledger.entries()) == 5
    calls = probe.call_count
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    watched[0] = issue(42, title, "Re-queue notes\n\nDetails")
    picked = main_mod.next_task_issue(config, type(ledger)(ledger.path))
    assert picked["task"] == watched[0]["task"]
    assert picked["workflow_text"].startswith("Follow up\n\nRe-queue notes")
    assert "Before:" in picked["workflow_text"] and "After:" in picked["workflow_text"]
    assert probe.call_count == calls


@pytest.mark.parametrize(("title", "reason"), [
    ("[heartbeat pr 123 until 2000-01-01T00:00:00Z] Follow up", "heartbeat_timeout"),
    ("[heartbeat pr 0 until never] Follow up", "heartbeat_invalid"),
])
def test_heartbeat_stall_retries_settlement_without_probing(
    main_mod, feedback_mod, config_mod, ledger_mod, tmp_path, monkeypatch, title, reason,
):
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)
    watched = issue(42, title, "Details")
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    monkeypatch.setattr(main_mod, "list_task_issues", lambda repo: [watched])
    source = dict(watched, state="open", labels=[{"name": "crew-task"}, {"name": "bug"}])
    monkeypatch.setattr(feedback_mod, "task_issue_runnable", mock.Mock(return_value=True))
    monkeypatch.setattr(feedback_mod, "report_stalled", report := mock.Mock())
    monkeypatch.setattr(feedback_mod, "ensure_label", mock.Mock())
    monkeypatch.setattr(feedback_mod, "comment_on_task_issue", mock.Mock())
    monkeypatch.setattr(feedback_mod, "_issue_api", api := mock.Mock(side_effect=[
        source, RuntimeError("close unavailable"), source, {},
    ]))
    guards = ("heartbeat_snapshot", "ensure_task_branch", "build_roles", "diagnose_stall", "task_limits")
    for guard in guards:
        monkeypatch.setattr(main_mod, guard, mock.Mock(side_effect=AssertionError(guard)))
    assert main_mod.next_task_issue(config, ledger) is None
    assert main_mod.next_task_issue(config, type(ledger)(ledger.path)) is None
    for guard in guards:
        getattr(main_mod, guard).assert_not_called()
    [stalled] = [row for row in ledger.entries() if row["event"].startswith("task_")]
    assert stalled["reason"] == reason
    if reason == "heartbeat_invalid":
        assert "Use [heartbeat" in stalled["evidence"]
    assert report.call_count == 2
    assert report.call_args.kwargs == dict(reason=reason, issue_number=42)
    assert "state=closed" in api.call_args.args
    assert "labels[]=stalled" in api.call_args.args and "labels[]=bug" in api.call_args.args
    assert not ledger.spend_entries()


def test_one_shot_rejects_heartbeat(main_mod, capsys):
    assert main_mod.main(["[heartbeat pr 123 until 2099-01-01T18:00:00Z] Follow up"]) == 2
    assert "one-shot mode cannot watch" in capsys.readouterr().err


# --- config: project endpoint required ---


def test_project_endpoint_validates(config_mod):
    config = make_config(config_mod)
    config.validate()  # must not raise


def test_account_endpoint_derives(config_mod):
    """The bare account endpoint is a valid derivation source now:
    it names the same account, so it resolves to the classic
    endpoint. (It was rejected before the Nov 19 endpoint switch,
    when the Foundry project endpoint was the only accepted shape.)"""
    config = make_config(
        config_mod, FOUNDRY_PROJECT_ENDPOINT=ACCOUNT_ENDPOINT
    )
    config.validate()  # must not raise
    assert (
        config.resolve_azure_openai_endpoint()
        == "https://foundry-gpt-vaxvu3c2.openai.azure.com"
    )


# --- poll interval and one-shot mode ---


def test_smoke_runs_one_token_unit_and_records_it(main_mod, monkeypatch):
    ledger = mock.Mock(spec=main_mod.TableLedger)
    monkeypatch.setattr(main_mod, "build_ledger", mock.Mock(return_value=ledger))
    response = mock.Mock()
    response.messages = [mock.Mock()]
    response.text = "OK"
    client = mock.AsyncMock()
    client.get_response.return_value = response
    monkeypatch.setattr(main_mod, "build_smoke_client", mock.Mock(return_value=client))
    monkeypatch.delenv("FOUNDRY_PROJECT_ENDPOINT", raising=False)
    monkeypatch.delenv("FOUNDRY_GPT_ENDPOINT", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    for name in ("_poll_tasks", "default_task_done", "build_roles", "run_one_task"):
        monkeypatch.setattr(main_mod, name, mock.Mock(side_effect=AssertionError(name)))
    assert main_mod.main(["--smoke"]) == 0
    client.get_response.assert_called_once()
    ledger.enqueue.assert_called_once()
    event, fields = ledger.enqueue.call_args.args[0], ledger.enqueue.call_args.args[1]
    assert event == "smoke" and fields["verdict"] == "ok"
    assert ledger.enqueue.call_args.kwargs.get("acknowledge") is True
    ledger.record.assert_not_called()


def test_smoke_treats_throttling_as_healthy(main_mod, monkeypatch):
    ledger = mock.Mock(spec=main_mod.TableLedger)
    monkeypatch.setattr(main_mod, "build_ledger", mock.Mock(return_value=ledger))
    throttled = Exception("429 Too Many Requests")
    throttled.status_code = 429
    client = mock.AsyncMock()
    client.get_response.side_effect = throttled
    monkeypatch.setattr(main_mod, "build_smoke_client", mock.Mock(return_value=client))
    assert main_mod.main(["--smoke"]) == 0
    event, fields = ledger.enqueue.call_args.args[0], ledger.enqueue.call_args.args[1]
    assert event == "smoke" and fields["verdict"] == "throttled"


def test_smoke_fails_on_auth_error(main_mod, monkeypatch):
    ledger = mock.Mock(spec=main_mod.TableLedger)
    monkeypatch.setattr(main_mod, "build_ledger", mock.Mock(return_value=ledger))
    denied = Exception("401 Unauthorized")
    denied.status_code = 401
    client = mock.AsyncMock()
    client.get_response.side_effect = denied
    monkeypatch.setattr(main_mod, "build_smoke_client", mock.Mock(return_value=client))
    assert main_mod.main(["--smoke"]) == 1
    ledger.enqueue.assert_not_called()


def test_poll_seconds_default_is_60(main_mod, monkeypatch):
    monkeypatch.delenv("CREW_POLL_SECONDS", raising=False)
    assert main_mod.poll_seconds() == 60


def test_poll_seconds_env_override(main_mod, monkeypatch):
    monkeypatch.setenv("CREW_POLL_SECONDS", "30")
    assert main_mod.poll_seconds() == 30


HEAD = "a" * 40


def _snapshot(review, ledger, number=1, head=HEAD):
    review.target = require_crew("tools").TaskPR(review.branch, number, head)
    review.before = len(ledger.sign_offs(number))


def _record_sign_off(ledger_mod, path, verdict="approved", pr_number=1, notes="", issue_number=None):
    """A reviewer sign-off in the local sign-off ledger file."""
    ledger_mod.Ledger(path).record(
        "review_sign_off", pr_number=pr_number, verdict=verdict, notes=notes,
        issue_number=issue_number, head_sha=HEAD
    )


def _run_task_recording_sign_off(ledger_mod, path, outputs, verdict="approved", **kw):
    """A mocked run_task that records a sign-off mid-run, like the
    real reviewer tool does, then returns the workflow outputs."""
    async def _run(workflow, task, config, *, review, lessons, diagnose=None, audit=None, comment=None):
        try:
            _snapshot(review, ledger_mod.Ledger(path), kw.get("pr_number", 1))
        except OSError:
            pass  # The settlement test exercises an unavailable snapshot.
        _record_sign_off(ledger_mod, path, verdict=verdict, issue_number=review.issue_number, **kw)
        return outputs
    return mock.AsyncMock(side_effect=_run)


def test_stalled_issue_payload(feedback_mod):
    payload = feedback_mod.stalled_issue_payload("Fix X", "hit the cap")
    assert payload["title"] == "[crew] Stalled: Fix X"
    assert "not done" in payload["body"]
    with pytest.raises(ValueError):
        feedback_mod.stalled_issue_payload("", "hit the cap")
    with pytest.raises(ValueError):
        feedback_mod.stalled_issue_payload("Fix X", "")


def test_changes_requested_sign_off_records_stalled(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    """A reviewer changes_requested settles the task as stalled with
    the review notes — never as finished."""
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    monkeypatch.setattr(
        main_mod, "run_task",
        _run_task_recording_sign_off(
            ledger_mod, path, ["merged nothing"], verdict="changes_requested",
            pr_number=7, notes="fix the test",
        ),
    )
    stalled = mock.Mock(return_value="https://example/2")
    monkeypatch.setattr(main_mod, "report_stalled", stalled)
    comment = mock.Mock()
    monkeypatch.setattr(main_mod, "comment_on_task_issue", comment)
    assert main_mod.run_one_task(config, ledger, "do the thing") == 1
    task_events = [e for e in ledger.entries() if e["event"].startswith("task_")]
    assert {"task_started", "task_stalled"} <= {e["event"] for e in task_events}
    # Started exactly once: one start per run.
    assert sum(1 for e in task_events if e["event"] == "task_started") == 1
    # Settled exactly once: one terminal event, and no other.
    terminal = [e["event"] for e in task_events
                if e["event"] in ("task_stalled", "task_finished", "task_failed")]
    assert terminal == ["task_stalled"]
    stalled_event = next(e for e in task_events if e["event"] == "task_stalled")
    assert stalled_event["reason"] == "review"
    stalled.assert_called_once()
    assert stalled.call_args.kwargs["reason"] == "review"
    assert "fix the test" in stalled.call_args.args[2]
    comment.assert_not_called()


def test_run_one_task_sets_up_the_task_branch(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    """Deterministic branching (Nov 27, #75): run_one_task creates
    crew/task-<n> before the workflow runs and tells the workflow
    the branch is already checked out; the ledger keeps the original
    task text."""
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    seen: list[str] = []
    ensure = mock.Mock(side_effect=lambda branch, ledger_path: branch)
    monkeypatch.setattr(main_mod, "ensure_task_branch", ensure)
    def build_roles(config):
        ensure.assert_called_once_with("crew/task-7", path)
        return mock.Mock()

    monkeypatch.setattr(main_mod, "build_roles", build_roles)
    async def _run(workflow, task, config, *, review, lessons, diagnose=None, audit=None, comment=None):
        assert review.issue_number == 7 and review.branch == "crew/task-7"
        _snapshot(review, ledger)
        seen.append(task)
        _record_sign_off(ledger_mod, path, verdict="approved", pr_number=1, issue_number=7)
        return ["merged PR #1"]

    monkeypatch.setattr(main_mod, "run_task", _run)
    monkeypatch.setattr(main_mod, "report_stalled", mock.Mock())
    comment = mock.Mock(return_value="https://example/issues/7#issuecomment-1")
    monkeypatch.setattr(main_mod, "comment_on_task_issue", comment)
    assert main_mod.run_one_task(config, ledger, "do the thing", issue_number=7) == 0
    ensure.assert_called_once_with("crew/task-7", path)
    # A duplicate workflow invocation would execute the task twice.
    assert len(seen) == 1
    prompt = seen[0]
    assert prompt.splitlines()[0] == "do the thing"
    assert prompt.partition("Work on branch:")[2].split()[:1] == ["crew/task-7"]
    assert "checked out for this task" in prompt
    assert "do not create another branch" in prompt
    [started] = [e for e in ledger.entries() if e["event"] == "task_started"]
    assert started["task"] == "do the thing"
    assert started["branch"] == "crew/task-7"
    # The run settles on its own issue: the full done note as a
    # comment first, then a bare close — no new issue is opened.
    note = comment.call_args.args[2]
    assert "PR: https://github.com/warni001/agent-crew/pull/1" in note
    assert f"Head SHA: `{HEAD}`" in note
    assert "approved" in note.lower()
    main_mod.close_task_issue.assert_called_once_with(config.repo, 7)


@pytest.mark.parametrize("error", ["git fetch failed", "workspace still dirty on main:\n D infra/main.bicep"])
def test_run_one_task_stops_when_setup_fails(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch, caplog, error,
):
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(
        main_mod, "ensure_task_branch",
        mock.Mock(side_effect=RuntimeError(error)),
    )
    build_roles, run, close = mock.Mock(), mock.AsyncMock(), mock.Mock()
    monkeypatch.setattr(main_mod, "build_roles", build_roles)
    monkeypatch.setattr(main_mod, "run_task", run)
    monkeypatch.setattr(main_mod, "close_task_issue", close)
    assert main_mod.run_one_task(config, ledger, "do the thing", issue_number=7) == 1
    build_roles.assert_not_called()
    run.assert_not_called()
    entries = ledger.entries()
    [started] = [e for e in entries if e["event"] == "task_started"]
    failed = [e for e in entries if e["event"] == "task_failed"][0]
    assert {"spend", "call_counts"} <= {e["event"] for e in entries}
    assert "branch" not in started
    assert failed["error"] == error
    assert error in caplog.text
    close.assert_called_once_with(
        config.repo, 7, f"Failed to prepare the task workspace:\n\n{error}", not_planned=True,
    )


@pytest.mark.parametrize("failure", ["initial", "final"])
def test_unreadable_sign_off_ledger_stalls(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch, failure,
):
    ledger = make_ledger(ledger_mod, tmp_path)
    path = str(ledger.path)
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    error = OSError("unreadable sign-off ledger")
    reads = [error] if failure == "initial" else [[], error]
    monkeypatch.setattr(ledger_mod.Ledger, "sign_offs", mock.Mock(side_effect=reads))
    monkeypatch.setattr(main_mod, "build_roles", mock.Mock())
    monkeypatch.setattr(
        main_mod, "run_task", _run_task_recording_sign_off(ledger_mod, path, ["output"]),
    )
    stalled = mock.Mock()
    comment = mock.Mock()
    monkeypatch.setattr(main_mod, "report_stalled", stalled)
    monkeypatch.setattr(main_mod, "comment_on_task_issue", comment)

    assert main_mod.run_one_task(config, ledger, "task") == 1
    events = [e for e in ledger.entries() if e["event"].startswith("task_")]
    assert {"task_started", "task_stalled"} <= {e["event"] for e in events}
    # Started exactly once: one start per run.
    assert sum(1 for e in events if e["event"] == "task_started") == 1
    # Settled exactly once: one terminal event, and no other.
    terminal = [e["event"] for e in events
                if e["event"] in ("task_stalled", "task_finished", "task_failed")]
    assert terminal == ["task_stalled"]
    stalled_event = next(e for e in events if e["event"] == "task_stalled")
    assert stalled_event["reason"] == "review_unavailable"
    stalled.assert_called_once()
    assert stalled.call_args.kwargs["reason"] == "review_unavailable"
    assert "unknown (sign-off ledger unreadable)" in stalled.call_args.args[2]
    comment.assert_not_called()


def test_changes_requested_plus_approved_finishes(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    """A changes_requested on one PR does not stall a sweep that
    approved another: per-PR blockers are not task blockers."""
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)

    async def _run(workflow, task, config, *, review, lessons, diagnose=None, audit=None, comment=None):
        _snapshot(review, ledger, 8)
        _record_sign_off(
            ledger_mod, path, verdict="changes_requested",
            pr_number=7, notes="fix the test",
        )
        _record_sign_off(
            ledger_mod, path, verdict="approved", pr_number=8, notes="",
        )
        return ["merged PR #8"]

    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    monkeypatch.setattr(main_mod, "run_task", _run)
    stalled = mock.Mock(return_value="https://example/2")
    monkeypatch.setattr(main_mod, "report_stalled", stalled)
    assert main_mod.run_one_task(config, ledger, "do the thing") == 0
    task_events = [e for e in ledger.entries() if e["event"].startswith("task_")]
    assert {"task_started", "task_finished"} <= {e["event"] for e in task_events}
    # Started exactly once: one start per run.
    assert sum(1 for e in task_events if e["event"] == "task_started") == 1
    # Settled exactly once: one terminal event, and no other.
    terminal = [e["event"] for e in task_events
                if e["event"] in ("task_stalled", "task_finished", "task_failed")]
    assert terminal == ["task_finished"]
    stalled.assert_not_called()


def test_no_sign_off_records_stalled(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    """No review recorded means nothing shipped: the run stalls
    instead of claiming a finish with zero PRs (the Nov 19
    hollow-done mistake)."""
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    monkeypatch.setattr(main_mod, "run_task", mock.AsyncMock(return_value=["done"]))
    stalled = mock.Mock(return_value="https://example/2")
    monkeypatch.setattr(main_mod, "report_stalled", stalled)
    comment = mock.Mock()
    monkeypatch.setattr(main_mod, "comment_on_task_issue", comment)
    assert main_mod.run_one_task(config, ledger, "do the thing") == 1
    task_events = [e for e in ledger.entries() if e["event"].startswith("task_")]
    assert {"task_started", "task_stalled"} <= {e["event"] for e in task_events}
    # Started exactly once: one start per run.
    assert sum(1 for e in task_events if e["event"] == "task_started") == 1
    # Settled exactly once: one terminal event, and no other.
    terminal = [e["event"] for e in task_events
                if e["event"] in ("task_stalled", "task_finished", "task_failed")]
    assert terminal == ["task_stalled"]
    stalled_event = next(e for e in task_events if e["event"] == "task_stalled")
    assert stalled_event["reason"] == "no_review"
    assert stalled.call_args.kwargs["reason"] == "no_review"
    comment.assert_not_called()


def test_builder_no_action_stalls(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    """A builder that made no tool call stalls as builder_no_action,
    not no_review — the Nov 27 #75 clean re-test returned an empty
    builder response, and no_review blamed the review for a build
    that never happened."""
    from agent_framework import AgentResponse, Content, Message

    def _resp(name, text):
        return AgentResponse(
            messages=[
                Message(
                    role="assistant",
                    contents=[Content.from_text(text)],
                    author_name=name,
                )
            ],
            response_id=f"resp-{name}",
        )

    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    monkeypatch.setattr(
        main_mod, "run_task",
        mock.AsyncMock(return_value=[
            _resp("planner", "plan is ready"),
            _resp("builder", ""),
            _resp("reviewer", "no PR to review"),
            _resp("merger", "nothing to merge"),
        ]),
    )
    stalled = mock.Mock(return_value="https://example/2")
    monkeypatch.setattr(main_mod, "report_stalled", stalled)
    comment = mock.Mock()
    monkeypatch.setattr(main_mod, "comment_on_task_issue", comment)
    assert main_mod.run_one_task(config, ledger, "do the thing") == 1
    task_events = [e for e in ledger.entries() if e["event"].startswith("task_")]
    assert {"task_started", "task_stalled"} <= {e["event"] for e in task_events}
    # Started exactly once: one start per run.
    assert sum(1 for e in task_events if e["event"] == "task_started") == 1
    # Settled exactly once: one terminal event, and no other.
    terminal = [e["event"] for e in task_events
                if e["event"] in ("task_stalled", "task_finished", "task_failed")]
    assert terminal == ["task_stalled"]
    stalled_event = next(e for e in task_events if e["event"] == "task_stalled")
    assert stalled_event["reason"] == "builder_no_action"
    assert stalled.call_args.kwargs["reason"] == "builder_no_action"
    comment.assert_not_called()


def test_approved_sign_off_finishes(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    """An approved sign-off during the run lets it finish."""
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    monkeypatch.setattr(
        main_mod, "run_task",
        _run_task_recording_sign_off(ledger_mod, path, ["merged PR #1"]),
    )
    assert main_mod.run_one_task(config, ledger, "do the thing") == 0
    task_events = [e for e in ledger.entries() if e["event"].startswith("task_")]
    assert {"task_started", "task_finished"} <= {e["event"] for e in task_events}
    # Started exactly once: one start per run.
    assert sum(1 for e in task_events if e["event"] == "task_started") == 1
    # Settled exactly once: one terminal event, and no other.
    terminal = [e["event"] for e in task_events
                if e["event"] in ("task_stalled", "task_finished", "task_failed")]
    assert terminal == ["task_finished"]


def test_stale_sign_off_before_run_is_ignored(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    """A changes_requested from an earlier run must not stall this
    one: only sign-offs recorded during this run count."""
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    _record_sign_off(ledger_mod, path, verdict="changes_requested", pr_number=3, notes="old")
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    monkeypatch.setattr(
        main_mod, "run_task",
        _run_task_recording_sign_off(ledger_mod, path, ["merged PR #4"]),
    )
    assert main_mod.run_one_task(config, ledger, "do the thing") == 0


def test_ledger_failure_does_not_kill_run(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch, caplog):
    """A ledger PermissionError (the live crash-loop cause) warns and the
    task still runs: the ledger is an audit trail, not the work itself.
    The run still needs its approved sign-off to finish — recorded
    here into the sign-off file the gate reads, like the real
    reviewer tool does."""
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = mock.Mock()
    ledger.record.side_effect = PermissionError("Permission denied")
    ledger.active_lessons.side_effect = OSError("read failed")
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    monkeypatch.setattr(
        main_mod, "run_task",
        _run_task_recording_sign_off(ledger_mod, path, ["done"]),
    )
    assert main_mod.run_one_task(config, ledger, "do the thing") == 0
    run_task = main_mod.run_task
    run_task.assert_awaited_once()
    assert run_task.await_args.kwargs["lessons"] == []
    assert "could not read lessons: read failed" in caplog.text


def test_main_explicit_task_runs_once(main_mod, ledger_mod, tmp_path, monkeypatch):
    path = str(tmp_path / "ledger.jsonl")
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", PROJECT_ENDPOINT)
    monkeypatch.setenv("KEY_VAULT_URL", "https://kv-example.vault.azure.net/")
    monkeypatch.setenv("CREW_LEDGER_PATH", path)
    monkeypatch.delenv("CREW_LEDGER_TABLE_URL", raising=False)
    monkeypatch.delenv("CONTAINER_APP_NAME", raising=False)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    # One-shot runs have no issue number: the branch is the task hash.
    monkeypatch.setattr(
        main_mod, "ensure_task_branch", lambda branch, ledger_path: branch,
    )
    run_task = _run_task_recording_sign_off(ledger_mod, path, ["done"])
    monkeypatch.setattr(main_mod, "run_task", run_task)
    comment = mock.Mock()
    monkeypatch.setattr(main_mod, "comment_on_task_issue", comment)
    assert main_mod.main(["do the thing"]) == 0
    # A one-shot run settles without touching any issue: no done
    # note, no close, no new issue.
    comment.assert_not_called()
    main_mod.close_task_issue.assert_not_called()
    task_events = [e["event"] for e in ledger_mod.Ledger(path).entries() if e["event"].startswith("task_")]
    assert {"task_started", "task_finished"} <= set(task_events)
    # Started exactly once: one start per run.
    assert task_events.count("task_started") == 1
    # Settled exactly once: one terminal event, and no other.
    terminal = [e for e in task_events
                if e in ("task_stalled", "task_finished", "task_failed")]
    assert terminal == ["task_finished"]
    run_task.assert_awaited_once()
    assert run_task.await_args.args[1].startswith(
        "do the thing\n\nWork on branch: crew/task-"
    )


# --- settlement closes the original issue and tags it on stalls ---


def _stall_mocks(main_mod, monkeypatch):
    """Mock the feedback calls a stall makes; return them."""
    stalled = mock.Mock(return_value="https://example/stalled")
    close = mock.Mock()
    tag = mock.Mock()
    monkeypatch.setattr(main_mod, "report_stalled", stalled)
    monkeypatch.setattr(main_mod, "close_task_issue", close)
    monkeypatch.setattr(main_mod, "tag_task_stalled", tag)
    monkeypatch.setattr(main_mod, "comment_on_task_issue", mock.Mock())
    return stalled, close, tag


@pytest.mark.parametrize('stalled', [True, False])
def test_preservation_report_keeps_original_failure(main_mod, config_mod, ledger_mod, tmp_path,
                                                     monkeypatch, stalled):
    ledger = make_ledger(ledger_mod, tmp_path)
    config = make_config(config_mod, CREW_LEDGER_PATH=str(ledger.path))
    result = dict(branch='crew/task-42', head_sha=HEAD, outcome='failed', detail='push rejected')
    fallback = dict(result, outcome='pushed', detail='saved later work')
    error = 'original builder evidence'

    async def run(*args, review, **kwargs):
        review.builder_checkpoints.append(result)
        review.preservation = fallback
        if stalled:
            raise main_mod.TaskStalled('builder_no_pr', error, [])
        raise main_mod.TaskLimitExceeded('task_time_limit', error)

    monkeypatch.setattr(main_mod, 'build_roles', mock.Mock())
    monkeypatch.setattr(main_mod, 'run_task', run)
    monkeypatch.setattr(main_mod, 'stall_fix_source', mock.Mock(return_value=None))
    report, close, _ = _stall_mocks(main_mod, monkeypatch)
    assert main_mod.run_one_task(config, ledger, 'fix it', 42) == 1
    kind = "task_stalled" if stalled else "task_failed"
    event = [e for e in ledger.entries() if e["event"] == kind][0]
    assert event['builder_checkpoints'] == [result]
    assert event['preservation'] == fallback
    assert event['reason'] == ('builder_no_pr' if stalled else 'task_time_limit')
    assert event['evidence' if stalled else 'error'] == error
    note = close.call_args.args[2]
    for text in (error, 'crew/task-42', HEAD, 'checkpoint 1: failed', 'push rejected',
                 'preservation: pushed', 'saved later work'):
        assert text in note
    if stalled:
        assert 'push rejected' in report.call_args.args[2]


def test_stalled_run_closes_and_tags_original_issue(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    monkeypatch.setattr(main_mod, "run_task", mock.AsyncMock(return_value=["done"]))
    stalled, close, tag = _stall_mocks(main_mod, monkeypatch)
    # The stall-fix proposal is not under test here; the real path
    # is covered by test_stall_fix_handoff.
    monkeypatch.setattr(main_mod, "stall_fix_source", lambda *a, **k: None)
    assert main_mod.run_one_task(config, ledger, "do the thing", issue_number=42) == 1
    stalled.assert_called_once()
    summary = stalled.call_args.args[2]
    close.assert_called_once_with(config.repo, 42, f"Stalled: no_review\n\n{summary}", not_planned=True)
    tag.assert_called_once_with("warni001/agent-crew", 42)
    main_mod.comment_on_task_issue.assert_not_called()


@pytest.mark.parametrize("interrupted", [False, True])
def test_rejection_requeues_original_issue(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch, interrupted,
):
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    ledger.record("task_finished", task=main_mod.DEFAULT_TASK)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    queued = [issue(42, "do the thing", "Original body")]
    head = "a" * 40

    async def run(roles, task, config, *, review, lessons, diagnose=None, audit=None, comment=None):
        assert review.issue_number == 42
        assert "Work on branch: crew/task-42" in task
        if "Re-queue notes" in task:
            _snapshot(review, ledger, 7, "b" * 40)
            ledger.record("review_sign_off", issue_number=42, pr_number=7,
                          verdict="approved", head_sha="b" * 40)
            return ["fixed PR #7"]
        _snapshot(review, ledger, 7)
        ledger.record("review_sign_off", issue_number=42, pr_number=7,
                      verdict="approved", head_sha=head)
        ledger.record("review_sign_off", issue_number=42, pr_number=7,
                      verdict="changes_requested", head_sha=head, notes="fix the test")
        if interrupted:
            raise RuntimeError("workflow interrupted after review")
        return ["reviewed PR #7"]

    def requeue(repo, number, sign_off):
        assert (repo, number) == (config.repo, 42)
        assert sign_off == ledger.sign_offs(7)[-1]
        queued[0] = issue(42, queued[0]["title"], "Re-queue notes: fix the test\n\nOriginal body")
        return "https://example/issues/42"

    monkeypatch.setattr(main_mod, "run_task", run)
    monkeypatch.setattr(main_mod, "requeue_task_issue", requeue)
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    monkeypatch.setattr(main_mod, "list_task_issues", lambda repo: queued)
    stalled, close, tag = _stall_mocks(main_mod, monkeypatch)
    first = main_mod.next_task_issue(config, ledger)
    assert main_mod.run_one_task(config, ledger, first["task"], first["number"]) == 1
    kinds = {row["event"] for row in ledger.entries()}
    assert {"task_rework", "spend", "call_counts"} <= kinds
    for feedback in (stalled, close, tag, main_mod.comment_on_task_issue):
        feedback.assert_not_called()

    retry = main_mod.next_task_issue(config, ledger)
    assert retry["number"] == first["number"] == 42
    assert "fix the test" in retry["task"]
    assert main_mod.run_one_task(config, ledger, retry["task"], retry["number"]) == 0
    note = main_mod.comment_on_task_issue.call_args.args[2]
    assert "PR: https://github.com/warni001/agent-crew/pull/7" in note
    assert f"Head SHA: `{'b' * 40}`" in note
    close.assert_called_once_with(config.repo, 42)
    assert {row["branch"] for row in ledger.entries() if row["event"] == "task_started"} == {
        "crew/task-42",
    }


def test_review_unavailable_stall_closes_source_issue_once(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch
):
    """An unreadable review ledger stalls through the close-and-label
    helper: the source issue is closed once with the stall reason and
    summary, keeps the stalled label, and Done is never reported."""
    ledger = make_ledger(ledger_mod, tmp_path)
    path = str(ledger.path)
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    monkeypatch.setattr(
        ledger_mod.Ledger, "sign_offs",
        mock.Mock(side_effect=OSError("unreadable sign-off ledger")),
    )
    monkeypatch.setattr(main_mod, "build_roles", mock.Mock())
    monkeypatch.setattr(
        main_mod, "run_task",
        _run_task_recording_sign_off(ledger_mod, path, ["output"]),
    )
    stalled, close, tag = _stall_mocks(main_mod, monkeypatch)
    assert main_mod.run_one_task(config, ledger, "task", issue_number=42) == 1
    events = [e for e in ledger.entries() if e["event"].startswith("task_")]
    assert {"task_started", "task_stalled"} <= {e["event"] for e in events}
    # Started exactly once: one start per run.
    assert sum(1 for e in events if e["event"] == "task_started") == 1
    # Settled exactly once: one terminal event, and no other.
    terminal = [e["event"] for e in events
                if e["event"] in ("task_stalled", "task_finished", "task_failed")]
    assert terminal == ["task_stalled"]
    stalled_event = next(e for e in events if e["event"] == "task_stalled")
    assert stalled_event["reason"] == "review_unavailable"
    stalled.assert_called_once()
    assert stalled.call_args.kwargs["reason"] == "review_unavailable"
    summary = stalled.call_args.args[2]
    close.assert_called_once_with(
        config.repo, 42, f"Stalled: review_unavailable\n\n{summary}", not_planned=True,
    )
    tag.assert_called_once_with(config.repo, 42)
    main_mod.comment_on_task_issue.assert_not_called()


def test_stalled_run_without_issue_number_skips_marking(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    """A one-shot run has no original issue: stall posts the stalled
    issue and nothing else."""
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    monkeypatch.setattr(main_mod, "run_task", mock.AsyncMock(return_value=["done"]))
    stalled, close, tag = _stall_mocks(main_mod, monkeypatch)
    assert main_mod.run_one_task(config, ledger, "do the thing") == 1
    stalled.assert_called_once()
    close.assert_not_called()
    tag.assert_not_called()


@pytest.mark.parametrize("issue_number", [42, None])
@pytest.mark.parametrize("failed", [False, True])
def test_done_or_failed_run_closes_only_source_issue(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch, issue_number, failed
):
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    if failed:
        run = mock.AsyncMock(side_effect=RuntimeError("workflow failed"))
        comment = "Failed: the run raised an exception."
        event = "task_failed"
    else:
        run = _run_task_recording_sign_off(ledger_mod, path, ["merged PR #1"])
        comment = "Done: the task finished."
        event = "task_finished"
    monkeypatch.setattr(main_mod, "run_task", run)
    stalled, close, tag = _stall_mocks(main_mod, monkeypatch)
    assert main_mod.run_one_task(config, ledger, "do the thing", issue_number) == int(failed)
    rows = ledger.entries()
    assert {"spend", "call_counts"} <= {e["event"] for e in rows}
    # Reject conflicting terminal outcomes and duplicate writes of the same outcome.
    terminal = [e["event"] for e in rows
                if e["event"] in ("task_finished", "task_stalled", "task_failed")]
    assert terminal == [event]
    if issue_number is None:
        close.assert_not_called()
        main_mod.comment_on_task_issue.assert_not_called()
    elif failed:
        close.assert_called_once_with(
            config.repo, issue_number, comment, not_planned=True,
        )
        main_mod.comment_on_task_issue.assert_not_called()
    else:
        # The done note lands as a comment first, then a bare close.
        note = main_mod.comment_on_task_issue.call_args.args[2]
        assert "PR: https://github.com/warni001/agent-crew/pull/1" in note
        assert f"Head SHA: `{HEAD}`" in note
        assert "approved" in note.lower()
        close.assert_called_once_with(config.repo, issue_number)
    stalled.assert_not_called()
    tag.assert_not_called()


def test_stall_tolerates_close_and_label_failure(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch, caplog):
    """A close or label failure leaves the delivery pending: the
    stall is still recorded and reported, but the run exits
    SETTLEMENT_PENDING so the next batch retries the settlement
    instead of completing a delivery whose issue never showed it
    (#445)."""
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    monkeypatch.setattr(main_mod, "run_task", mock.AsyncMock(return_value=["done"]))
    stalled, close, tag = _stall_mocks(main_mod, monkeypatch)
    close.side_effect = RuntimeError("gh down")
    tag.side_effect = RuntimeError("gh down")
    assert main_mod.run_one_task(config, ledger, "do the thing", issue_number=42) == 2
    assert main_mod.SETTLEMENT_PENDING == 2
    stalled.assert_called_once()
    close.assert_called_once()
    tag.assert_called_once_with(config.repo, 42)
    assert "could not close task issue #42" in caplog.text
    task_events = [e for e in ledger.entries() if e["event"].startswith("task_")]
    assert {"task_started", "task_stalled"} <= {e["event"] for e in task_events}
    # Started exactly once: one start per run.
    assert sum(1 for e in task_events if e["event"] == "task_started") == 1
    # Settled exactly once: one terminal event, and no other.
    terminal = [e["event"] for e in task_events
                if e["event"] in ("task_stalled", "task_finished", "task_failed")]
    assert terminal == ["task_stalled"]


def test_next_task_issue_returns_number(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)
    queued = [issue(1, "Old job"), issue(2, "New job")]
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    monkeypatch.setattr(main_mod, "list_task_issues", lambda repo: queued)
    picked = main_mod.next_task_issue(config, ledger)
    assert picked == {"task": "Old job", "number": 1}


def test_next_task_issue_default_task_has_no_number(main_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    config = make_config(config_mod)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: False)
    # Polling still lists issues when the default task fills the batch:
    # waiting watches must be serviced independently of the start cap.
    listing = mock.Mock(return_value=[])
    monkeypatch.setattr(main_mod, "list_task_issues", listing)
    picked = main_mod.next_task_issue(config, ledger)
    assert picked == {"task": main_mod.DEFAULT_TASK, "number": None}
    listing.assert_called_once_with(config.repo)


@pytest.mark.parametrize(("cap", "stop_after_first", "expected"), [
    (None, False, [1]),
    ("2", False, [1, 3]),
    ("2", True, [1]),
])
def test_main_limits_task_starts_per_poll(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch, cap, stop_after_first, expected,
):
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", PROJECT_ENDPOINT)
    if cap is None:
        monkeypatch.delenv("CREW_MAX_TASKS_PER_POLL", raising=False)
    else:
        monkeypatch.setenv("CREW_MAX_TASKS_PER_POLL", cap)
    monkeypatch.setattr(main_mod, "build_ledger", lambda config: ledger)
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    queued = [issue(1, "Oldest"), issue(2, "Oldest"), issue(3, "Next"), issue(4, "Later")]
    listing = mock.Mock(return_value=queued)
    monkeypatch.setattr(main_mod, "list_task_issues", listing)
    started = []
    slept = []

    def run(config, ledger, task, *, issue_number):
        started.append(issue_number)
        ledger.record("task_failed", task=task)
        # The real run closes the issue at settlement; list_task_issues
        # returns only open issues, so the run leaves the queue.
        queued.remove(next(row for row in queued if row["number"] == issue_number))
        return 1

    def stop(*args):
        return "test stop" if slept or (stop_after_first and started) else None

    monkeypatch.setattr(main_mod, "run_one_task", run)
    monkeypatch.setattr(main_mod, "stop_reason", stop)
    monkeypatch.setattr(main_mod.time, "sleep", slept.append)
    assert main_mod.main([]) == 0
    assert started == expected
    listing.assert_called_once()
    assert bool(slept) is not stop_after_first
    next_issue = main_mod.next_task_issue(make_config(config_mod), ledger)
    # The duplicate-text issue can run on a later poll: only the
    # within-batch dedup holds, so #2 ("Oldest") is next.
    assert next_issue["number"] == 2


@pytest.mark.parametrize("verdict", ["approved", "changes_requested"])
@pytest.mark.parametrize("mismatch", ["pr", "issue", "head", "stale", "moved", "superseded"])
def test_unverified_verdict_cannot_finish_or_requeue(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch, verdict, mismatch,
    no_real_branch_setup,
):
    tools = require_crew("tools")
    ledger = make_ledger(ledger_mod, tmp_path)
    config = make_config(config_mod, CREW_LEDGER_PATH=str(ledger.path))
    fields = dict(issue_number=42, pr_number=7, head_sha=HEAD, verdict=verdict)
    if mismatch == "pr":
        fields["pr_number"] = 8
    elif mismatch == "issue":
        fields["issue_number"] = 41
    elif mismatch == "head":
        fields["head_sha"] = "b" * 40
    elif mismatch == "stale":
        ledger.record("review_sign_off", **fields)

    async def run(roles, task, config, *, review, lessons, diagnose=None, audit=None, comment=None):
        _snapshot(review, ledger, 7)
        if mismatch != "stale":
            ledger.record("review_sign_off", **fields)
        if mismatch == "superseded":
            ledger.record("review_sign_off", **(fields | {"head_sha": "b" * 40}))
        # Also exercise the error-path re-queue decision.
        if verdict == "changes_requested":
            raise RuntimeError("interrupted after review")
        return ["reviewed"]

    if mismatch == "moved":
        monkeypatch.setattr(tools.TaskPR, "verify", no_real_branch_setup)
        monkeypatch.setattr(tools, "_pr_view", mock.Mock(return_value={
            "headRefOid": "b" * 40, "headRefName": "crew/task-42", "baseRefName": "main",
            "state": "OPEN", "isCrossRepository": False,
        }))
    monkeypatch.setattr(main_mod, "run_task", run)
    monkeypatch.setattr(main_mod, "build_roles", mock.Mock())
    monkeypatch.setattr(main_mod, "requeue_task_issue", requeue := mock.Mock())
    _stall_mocks(main_mod, monkeypatch)
    # The stall-fix proposal is not under test here; the real path
    # is covered by test_stall_fix_handoff.
    monkeypatch.setattr(main_mod, "stall_fix_source", lambda *a, **k: None)
    assert main_mod.run_one_task(config, ledger, "task", issue_number=42) == 1
    requeue.assert_not_called()
    main_mod.comment_on_task_issue.assert_not_called()
    # Reject conflicting terminal outcomes and duplicate writes of the same outcome.
    terminal = [e["event"] for e in ledger.entries()
                if e["event"] in ("task_finished", "task_stalled", "task_failed")]
    assert terminal == ["task_stalled" if verdict == "approved" else "task_failed"]


@pytest.fixture
def blocked_queue(main_mod, feedback_mod, config_mod, ledger_mod, tmp_path, monkeypatch):
    config = make_config(config_mod, CREW_LEDGER_PATH=str(tmp_path / "ledger.jsonl"))
    ledger = make_ledger(ledger_mod, tmp_path)
    ledger.record("task_finished", task=main_mod.DEFAULT_TASK)
    ledger.record("task_stalled", task="Source\n\nOriginal body")
    repo = config.repo
    source = dict(number=113, title="Source", body="Original body", state="closed",
                  labels=[{"name": name} for name in ("crew-task", "stalled", "bug")])
    blocker = dict(number=130, state="open", state_reason=None, labels=[{"name": "crew-task"}],
                   repository_url=f"https://api.github.com/repos/{repo}")
    report = dict(number=200, title="[crew] Stalled: Source", state="open", labels=[],
                  body="<!-- crew-settlement: issue:113 -->\n\nTask stalled: Source", user={"id": 1})
    foreign = dict(report, number=201, user={"id": 2})
    settings = {"linked": True, "pr": "OPEN", "fail_patch": False,
                "closing_prs": [], "older_prs": [], "extra_native": []}
    extra = dict(blocker, number=131)
    comments = []

    def gh(cmd, *, raw_stdout):
        assert raw_stdout and cmd[:2] == ["gh", "api"]
        if cmd[2] == "graphql":
            return json.dumps([{"data": {"repository": {"issue": {
                "closedByPullRequestsReferences": {"nodes": settings["closing_prs"]},
            }}}}])
        assert cmd[2:4] == ["--hostname", "github.com"]
        path = next(arg.removeprefix(f"repos/{repo}/issues") for arg in cmd
                    if arg.startswith(f"repos/{repo}/issues"))
        if path == "?state=all&labels=crew-task,stalled&per_page=100":
            result = [[source]] if {"name": "stalled"} in source["labels"] else [[]]
        elif path == "?state=open&per_page=100":
            # Serves both _matching_reports and list_task_issues
            # (issue #489: discovery pages this endpoint now); each
            # caller filters to the rows it owns.
            result = [[row for row in (source, report, foreign)
                       if row["state"] == "open"]]
        elif path == "/113/dependencies/blocked_by?per_page=100":
            result = [[blocker, *settings["extra_native"]] if settings["linked"] else []]
        elif path == "/200/comments?per_page=100":
            result = [[{"user": {"id": 1}, "body": text} for text in comments]]
        elif path == f"/{blocker['number']}/dependencies/blocked_by?per_page=100":
            result = [[]]
        elif path == f"/{blocker['number']}":
            result = blocker
        elif path == "/131":
            result = extra
        else:
            assert path == "/113"
            if "PATCH" in cmd:
                if "state=open" in cmd:
                    if settings["fail_patch"]:
                        raise RuntimeError("source update failed")
                    source["state"] = "open"
                    source["labels"] = [{"name": arg.split("=", 1)[1]} for arg in cmd
                                        if arg.startswith("labels[]=")]
                source["body"] = next(arg[5:] for arg in cmd if arg.startswith("body="))
            result = source
        return json.dumps(result)

    def list_json(repo, args):
        if args[:2] == ["pr", "list"]:
            assert args[args.index("--head") + 1] == f"crew/task-{blocker['number']}"
            assert not settings["closing_prs"], "explicit closing links bypass branch history"
            return [*settings["older_prs"],
                    {"number": 202, "state": settings["pr"], "baseRefName": "main",
                     "isCrossRepository": False}]
        raise AssertionError(f"unexpected _gh_json call: {args}")

    def close(repo, number, comment):
        assert number == 200 and report["state"] == "open"
        assert "Superseded" in comment and "/issues/113" in comment
        report["state"] = "closed"

    def comment(repo, number, text):
        assert number == 200
        comments.append(text)

    monkeypatch.setenv("CREW_GITHUB_USER_ID", "1")
    monkeypatch.setattr(feedback_mod, "_run", gh)
    monkeypatch.setattr(feedback_mod, "_gh_json", list_json)
    monkeypatch.setattr(feedback_mod, "close_task_issue", close)
    monkeypatch.setattr(feedback_mod, "comment_on_task_issue", comment)
    monkeypatch.setattr(main_mod, "reconcile_blocked_tasks", feedback_mod.reconcile_blocked_tasks)
    monkeypatch.setattr(main_mod, "task_issue_runnable", feedback_mod.task_issue_runnable)
    monkeypatch.setattr(main_mod, "default_task_done", lambda repo: True)
    return config, ledger, source, blocker, report, foreign, settings, comments


def test_blocked_task_resumes_after_merge_and_partial_update(main_mod, blocked_queue, monkeypatch):
    config, ledger, source, blocker, report, foreign, settings, comments = blocked_queue
    assert main_mod.next_task_issue(config, ledger) is None
    assert source["body"] == "blocked-by: #130 <!-- crew-native-blocker -->\nOriginal body"
    assert report["state"] == "open"

    blocker.update(state="closed", state_reason="completed")
    settings.update(pr="MERGED", fail_patch=True)
    settings["older_prs"] = [{"number": 150, "state": "CLOSED", "baseRefName": "main",
                              "isCrossRepository": False}]
    assert main_mod.next_task_issue(config, ledger) is None
    assert report["state"] == "closed" and foreign["state"] == "open"
    assert source["state"] == "closed" and "crew-unblock:" not in source["body"]

    settings["fail_patch"] = False
    retry = main_mod.next_task_issue(config, ledger)
    assert retry["number"] == 113
    assert "https://github.com/warni001/agent-crew/issues/130" in retry["task"]
    assert source["body"].startswith("## Re-queue notes")
    assert source["body"].endswith("Original body")
    assert "blocked-by:" not in source["body"]
    assert source["body"].count("crew-unblock: 1; 130") == 1
    assert source["labels"] == [{"name": "crew-task"}, {"name": "bug"}]
    assert main_mod.next_task_issue(config, ledger) == retry

    monkeypatch.setattr(main_mod, "build_roles", mock.Mock())
    monkeypatch.setattr(main_mod, "run_task", mock.AsyncMock(return_value=["no review"]))
    _stall_mocks(main_mod, monkeypatch)
    assert main_mod.run_one_task(config, ledger, retry["task"], retry["number"]) == 1
    [started] = [entry for entry in ledger.entries() if entry["event"] == "task_started"]
    assert started["branch"] == "crew/task-113"


def test_branch_merge_does_not_override_unmerged_closing_link(main_mod, blocked_queue):
    config, ledger, source, blocker, report, _, settings, comments = blocked_queue
    blocker.update(state="closed", state_reason="completed")
    settings.update(pr="MERGED", closing_prs=[{
        "number": 150, "baseRefName": "main", "merged": False,
        "repository": {"nameWithOwner": config.repo},
    }])
    assert main_mod.next_task_issue(config, ledger) is None
    assert source["state"] == "closed" and report["state"] == "open"
    assert "without landing" in comments[0]


@pytest.mark.parametrize("manual", [False, True])
def test_unlink_removes_only_native_mirror(main_mod, blocked_queue, manual):
    config, ledger, source, blocker, report, _, settings, _ = blocked_queue
    settings["extra_native"] = [dict(blocker, number=131)]
    assert main_mod.next_task_issue(config, ledger) is None
    assert "blocked-by: #131 <!-- crew-native-blocker -->\n" in source["body"]

    if manual:
        source["body"] += "\nblocked-by: #131\n"
    settings["extra_native"] = []
    blocker.update(state="closed", state_reason="completed")
    settings["pr"] = "MERGED"
    retry = main_mod.next_task_issue(config, ledger)
    assert "#131 <!-- crew-native-blocker -->" not in source["body"]
    if manual:
        assert retry is None
        assert source["body"].endswith("\nblocked-by: #131\n")
        assert source["state"] == "closed" and report["state"] == "open"
    else:
        assert retry["number"] == 113
        assert "crew-unblock: 1; 130" in source["body"]
        assert report["state"] == "closed"


def test_unlinking_last_native_blocker_keeps_stall(main_mod, blocked_queue):
    config, ledger, source, _, report, _, settings, comments = blocked_queue
    original = source["body"]
    assert main_mod.next_task_issue(config, ledger) is None
    assert "crew-native-blocker" in source["body"]

    settings["linked"] = False
    assert main_mod.next_task_issue(config, ledger) is None
    assert source["body"] == original
    assert source["state"] == "closed" and report["state"] == "open"
    assert not comments


@pytest.mark.parametrize("reason", ["completed", "duplicate", "not_planned", "cap"])
def test_blocked_task_needs_human_once(main_mod, blocked_queue, reason):
    config, ledger, source, blocker, report, foreign, settings, comments = blocked_queue
    blocker.update(state="closed", state_reason=reason)
    if reason == "cap":
        blocker["state_reason"] = "completed"
        settings["pr"] = "MERGED"
        source["body"] += "\n<!-- crew-unblock: 2; 99 -->"
    for _ in range(2):
        assert main_mod.next_task_issue(config, ledger) is None
    assert source["state"] == "closed" and report["state"] == "open"
    [text] = comments
    assert "Human action needed" in text
    assert ("two automatic re-queues" if reason == "cap" else "without landing") in text


def test_issue_with_new_blocker_is_not_runnable(main_mod, blocked_queue):
    config, _, source, _, _, _, settings, _ = blocked_queue
    source.update(state="open", labels=[{"name": "crew-task"}])
    assert not main_mod.task_issue_runnable(config.repo, 113, "Source\n\nOriginal body")
    settings["linked"] = False
    assert main_mod.task_issue_runnable(config.repo, 113, "Source\n\nOriginal body")


@pytest.mark.parametrize("overrides", [
    pytest.param({}, id="complete"),
    pytest.param({"enforcing_code": None}, id="missing-enforcer"),
    pytest.param({"enforcing_code": {"file": "crew/orchestration.py", "function": "run_task"}},
                 id="wrong-enforcer"),
    pytest.param({"files": ["crew/roles.py"]}, id="omitted-enforcing-file"),
    pytest.param({"files": ["crew/orchestration.py", "missing.py"]}, id="untracked-file"),
    pytest.param({"files": ["crew/orchestration.py", ".github/workflows/ci.yml"]}, id="workflow-file"),
    pytest.param({"candidates": [{"name": "Explicit create entries", "tradeoff": "Changes the gate"}] * 2},
                 id="not-distinct"),
    pytest.param({"candidates": [{"name": "Explicit create entries", "tradeoff": "Changes the gate"}]},
                 id="too-few-candidates"),
    pytest.param({"chosen": "Not a candidate"}, id="unknown-choice"),
    pytest.param({"rationale": " "}, id="missing-rationale"),
    pytest.param({"evidence": "Not an observed error"}, id="unsupported-evidence"),
])
def test_planner_stall_diagnosis_filing(main_mod, feedback_mod, blocked_queue, monkeypatch, tmp_path, overrides):
    config, ledger, source, _, _, _, settings, _ = blocked_queue
    settings["linked"] = False
    source.update(title="[ship] Split role instructions into skills",
                  body="Create skills/planner/SKILL.md for the planner procedure.")
    original = source["body"]
    roles = require_crew("roles")
    # The builder image may predate the diagnosis skill in the checkout.
    monkeypatch.setattr(roles, "_IMAGE_ASSETS", tmp_path / "absent-image")
    # Decision tail from 41aa723^: #204's gate had no create representation.
    old_gate = '''\
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p for p in paths):
        return "Planner's Files list must contain the paths to change."
    for path in paths:
        if listed is not None and path not in listed:
            return f"Planner did not find {path!r} in the repo file listing."
        if path not in verified:
            return f"Planner did not verify {path!r} in the task checkout."
    return None
'''
    monkeypatch.setattr(roles, "_PLANNER_GATE_SOURCE", old_gate)
    declaration = 'Files: ["skills/planner/SKILL.md"]'
    evidence = "Planner did not find 'skills/planner/SKILL.md' in the repo file listing."
    proposal = dict(
        title="Accept explicit create entries in the planner gate",
        evidence=evidence,
        enforcing_code=dict(file="crew/orchestration.py", function="_plan_read_problem"),
        mechanism=("The old gate required every edit path to appear in the tracked-file listing, "
                   "so it rejected the new skill path. Validate explicit create entries separately."),
        candidates=[
            dict(name="Seed the files", tradeoff="Unblocks one branch but adds setup."),
            dict(name="Change planner instructions", tradeoff="Cannot change what the old gate accepts."),
            dict(name="Explicit create entries",
                 tradeoff="Changes the gate while preserving verification for existing edits."),
        ],
        chosen="Explicit create entries",
        rationale="Supports new files while retaining verification for existing edits.",
        files=["crew/orchestration.py"],
    )
    agent = mock.Mock(run=mock.AsyncMock(return_value=json.dumps(proposal | overrides)))
    factory = mock.Mock(return_value=agent)
    monkeypatch.setattr(roles, "Agent", factory)
    monkeypatch.setattr(roles, "make_chat_client", mock.Mock())
    monkeypatch.setattr(roles, "list_repo_files", lambda: (
        "crew/orchestration.py\ncrew/roles.py\n.github/workflows/ci.yml\n"
    ))
    created = mock.Mock(return_value=f"https://github.com/{config.repo}/issues/130")
    monkeypatch.setattr(feedback_mod, "open_issue", created)
    task = feedback_mod.task_text(source["title"], original)
    main_mod._propose_stall_fix(config, ledger, task, 113, "planner_unverified", evidence,
                               planner_declaration=declaration)

    agent.run.assert_awaited_once()
    diagnostic = json.loads(agent.run.await_args.args[0])
    assert diagnostic["evidence"] == evidence
    assert diagnostic["task"] == task
    assert diagnostic["enforcing_source"] == old_gate
    assert diagnostic["planner_declaration"] == declaration
    assert "tools" not in factory.call_args.kwargs
    if overrides:
        created.assert_not_called()
        assert source["body"] == original
        assert not ledger.stall_fix_requested(113, 0)
        return

    created.assert_called_once()
    repo, title, body = created.call_args.args
    assert (repo, title) == (config.repo, f"[ship] {proposal['title']}")
    assert "crew/orchestration.py::_plan_read_problem" in body
    assert f"> {evidence}" in body
    assert proposal["mechanism"] in body
    assert 'Files: ["crew/orchestration.py"]' in body
    for candidate in proposal["candidates"]:
        assert f"{candidate['name']} — {candidate['tradeoff']}" in body
    assert f"Chosen fix: {proposal['chosen']}" in body
    assert proposal["rationale"] in body
    assert source["body"] == original + "\nblocked-by: #130\n"


@pytest.mark.parametrize("source_available", [True, False])
def test_planner_stall_diagnosis_holds_correct_rejection(
    main_mod, feedback_mod, blocked_queue, monkeypatch, source_available,
):
    from test_plan_listing import _plan_response

    config, ledger, source, _, _, _, settings, _ = blocked_queue
    settings["linked"] = False
    source.update(title="Edit an existing file", body="Update the README.md introduction.")
    original = source["body"]
    roles = require_crew("roles")
    if not source_available:
        monkeypatch.setattr(roles, "_PLANNER_GATE_SOURCE", None)

    listing = "crew/orchestration.py\n"
    # Under the router a gate rejection re-plans instead of
    # stalling: the planner gets the rejection evidence and
    # escalates with a question, so the run stalls
    # planner_question. A Mock that returns the same invalid plan
    # on every call would re-plan forever.
    from agent_framework import AgentResponse, Content, Message
    question = AgentResponse(messages=[Message(role="assistant", contents=[Content.from_text(
        'Files: []\n'
        'Question: Should the run proceed without README.md in the file listing?\n'
        'Options: proceed without it; stop\n'
        'Recommendation: stop, because the plan cannot be verified.'
    )])], response_id="resp-question")
    planner = mock.Mock(run=mock.AsyncMock(side_effect=[
        _plan_response(listing=listing, reads=("README.md",), files=["README.md"]),
        question,
    ]))
    monkeypatch.setattr(main_mod, "build_roles", lambda config: {"planner": planner})
    agent = mock.Mock(run=mock.AsyncMock(return_value="null"))
    factory = mock.Mock(return_value=agent)
    monkeypatch.setattr(roles, "Agent", factory)
    monkeypatch.setattr(roles, "make_chat_client", mock.Mock())
    monkeypatch.setattr(roles, "list_repo_files", lambda: listing + "README.md\n")
    monkeypatch.setattr(feedback_mod, "open_issue", created := mock.Mock())
    _stall_mocks(main_mod, monkeypatch)

    task = feedback_mod.task_text(source["title"], original)
    assert main_mod.run_one_task(config, ledger, task, 113) == 1
    [stall] = [row for row in ledger.entries()
               if row["event"] == "task_stalled" and row.get("issue_number") == 113]
    # The gate rejection re-planned; the planner escalated, so the
    # run stalls on the question, not on planner_unverified.
    # _propose_stall_fix does not file a diagnosis for a question
    # stall, so no diagnosis agent runs and no issue is opened.
    assert stall["reason"] == "planner_question"
    assert "Should the run proceed without README.md" in stall["evidence"]
    factory.assert_not_called()
    created.assert_not_called()
    assert source["body"] == original
    assert not ledger.stall_fix_requested(113, 0)


@pytest.mark.parametrize("end", ["merged", "unmerged", "no diagnosis", "second stall", "cap", "unlinked"])
def test_stall_fix_handoff(main_mod, feedback_mod, blocked_queue, monkeypatch, end):
    config, ledger, source, fix, report, _, settings, comments = blocked_queue
    settings["linked"] = False
    fix.update(labels=[], user={"id": 1})
    if end == "second stall":
        source.update(user={"id": 1}, body="Re-queue notes\n\n<!-- crew-stall-fix: issue:42 -->\n\nEdited")
        ledger.record("task_stalled", issue_number=113, task="Previous title and body")
    elif end == "cap":
        source["body"] += "\n<!-- crew-unblock: 2; 99 -->"
    original = source["body"]

    def create(repo, title, body):
        assert repo == config.repo and title == "[ship] Fix the planner gate"
        assert "Exact observed error" in body and "crew/orchestration.py" in body
        fix.update(title=title, body=body)
        return f"https://github.com/{repo}/issues/130"

    monkeypatch.setattr(feedback_mod, "open_issue", created := mock.Mock(side_effect=create))
    if end == "unlinked":
        issue_api = feedback_mod._issue_api

        def reject_link(repo, path, *args, **kwargs):
            if "PATCH" in args:
                raise RuntimeError("link failed")
            return issue_api(repo, path, *args, **kwargs)

        monkeypatch.setattr(feedback_mod, "_issue_api", reject_link)
    proposal = dict(
        title="Fix the planner gate", evidence="Exact observed error",
        enforcing_code=dict(file="crew/orchestration.py", function="_plan_read_problem"),
        mechanism="The gate pairs reads with the wrong results.",
        candidates=[dict(name="Match by call ID", tradeoff="Requires IDs on tool calls."),
                    dict(name="Match by position", tradeoff="Breaks for reordered results.")],
        chosen="Match by call ID", rationale="Works with reordered results.",
        files=["crew/orchestration.py"],
    )
    monkeypatch.setattr(main_mod, "diagnose_stall", diagnose := mock.AsyncMock(
        return_value=None if end == "no diagnosis" else proposal))
    monkeypatch.setattr(main_mod, "run_task", mock.AsyncMock(side_effect=
        main_mod.TaskStalled("planner_unverified", "Exact observed error", [])))
    monkeypatch.setattr(main_mod, "build_roles", mock.Mock())
    _stall_mocks(main_mod, monkeypatch)
    task = feedback_mod.task_text(source["title"], source["body"])
    assert main_mod.run_one_task(config, ledger, task, 113) == 1
    event = next(row for row in reversed(ledger.entries()) if row["event"] == "task_stalled")
    assert event["issue_number"] == 113 and event["evidence"] == "Exact observed error"
    if end in {"second stall", "cap", "no diagnosis"}:
        assert diagnose.await_count == (end == "no diagnosis")
        created.assert_not_called()
        return

    created.assert_called_once()
    if end == "unlinked":
        assert source["body"] == original
        reopened = type(ledger)(ledger.path)
        main_mod._propose_stall_fix(config, reopened, task, 113, "planner_unverified", "Exact observed error")
        created.assert_called_once()
        return
    assert fix["labels"] == [] and source["body"] == original + "\nblocked-by: #130\n"
    fix_task = feedback_mod.task_text(fix["title"], fix["body"])
    assert not main_mod.task_issue_runnable(config.repo, 130, fix_task)
    fix["labels"] = [{"name": "crew-task"}]
    assert main_mod.task_issue_runnable(config.repo, 130, fix_task)
    assert main_mod.next_task_issue(config, ledger) is None
    fix.update(state="closed", state_reason="completed", labels=[])
    if end == "unmerged":
        assert main_mod.next_task_issue(config, ledger) is None
        assert source["state"] == "closed" and report["state"] == "open"
        assert "without landing" in comments[0]
    else:
        settings["pr"] = "MERGED"
        retry = main_mod.next_task_issue(config, ledger)
        assert retry["number"] == 113 and "crew-unblock: 1; 130" in retry["task"]
        assert source["body"].endswith(original + "\n")
        assert report["state"] == "closed"
        assert main_mod.next_task_issue(config, ledger) == retry
