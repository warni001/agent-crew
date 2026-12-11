"""Settlement truth (#445): a run that finished must not report
success when its GitHub settlement failed, and the batch must not
complete a delivery whose settlement is pending.

Contract: _run_one_task returns SETTLEMENT_PENDING (2) when the work
reached its terminal outcome but the comment, close, or requeue
failed; _run_batch leaves that delivery pending so the next batch
retries the settlement, not the build. builder_tool_calls sums every
builder response, so a zero-action first attempt plus a successful
retry is not mistaken for builder_no_action.

All GitHub and Azure access is mocked; no network.
"""
from __future__ import annotations

from unittest import mock

import pytest
from agent_framework import AgentResponse, Content, Message

from conftest import require_crew
from test_main_loop import HEAD, _record_sign_off, _snapshot, make_config, make_ledger
from test_operator_modes import _dispatcher, _ledger

PROJECT_ENDPOINT = "https://foundry-gpt-vaxvu3c2.services.ai.azure.com/api/projects/crew"


@pytest.fixture
def main_mod():
    return require_crew("__main__")


@pytest.fixture
def dispatch_mod():
    return require_crew("dispatch")


@pytest.fixture
def orch_mod():
    return require_crew("orchestration")


@pytest.fixture
def config_mod():
    return require_crew("config")


@pytest.fixture
def ledger_mod():
    return require_crew("ledger")


@pytest.fixture(autouse=True)
def no_real_branch_setup(main_mod, monkeypatch):
    monkeypatch.setattr(main_mod, "ensure_task_branch", lambda branch, ledger_path: branch)
    target = require_crew("tools").TaskPR
    monkeypatch.setattr(target, "verify", mock.Mock())
    monkeypatch.setattr(main_mod, "close_task_issue", mock.Mock())
    monkeypatch.setattr(main_mod, "tag_task_stalled", mock.Mock())
    monkeypatch.setattr(main_mod, "reconcile_blocked_tasks", mock.Mock())
    monkeypatch.setattr(main_mod, "task_issue_runnable", mock.Mock(return_value=True))
    monkeypatch.setattr(main_mod, "_init_spend", mock.Mock())


@pytest.fixture(autouse=True)
def endpoint_env(monkeypatch):
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", PROJECT_ENDPOINT)
    monkeypatch.setenv("KEY_VAULT_URL", "https://kv-example.vault.azure.net/")
    monkeypatch.setenv("GITHUB_TOKEN", "token")


def _builder_response(calls: int):
    """A builder turn with `calls` tool calls, named as the builder."""
    contents = []
    for i in range(calls):
        contents.append(Content.from_function_call(
            call_id=f"call_{i}", name="read_file",
            arguments='{"path": "crew/roles.py"}',
        ))
    contents.append(Content.from_text("done"))
    return AgentResponse(
        messages=[Message(role="assistant", author_name="builder", contents=contents)],
        response_id="resp-builder",
    )


def _text_response(name, text):
    return AgentResponse(
        messages=[Message(role="assistant", author_name=name,
                          contents=[Content.from_text(text)])],
        response_id=f"resp-{name}",
    )


def _successful_run(main_mod, ledger_mod, ledger, path, monkeypatch):
    """Mock a workflow that merges PR #1 and is approved for it."""
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())

    async def _run(workflow, task, config, *, review, lessons,
                   diagnose=None, audit=None, comment=None):
        _snapshot(review, ledger, 1)
        _record_sign_off(ledger_mod, path, verdict="approved", pr_number=1, issue_number=7)
        return ["merged PR #1"]

    monkeypatch.setattr(main_mod, "run_task", _run)


# --- builder_tool_calls sums across attempts ---


def test_builder_tool_calls_sums_across_builder_attempts(orch_mod):
    """A zero-action first attempt plus a retry that acted is not
    builder_no_action: only the total across builder responses
    tells the two apart."""
    outputs = [
        _text_response("planner", "plan"),
        _builder_response(0),
        _text_response("reviewer", "changes, please"),
        _builder_response(1),
        _text_response("reviewer", "approved"),
    ]
    assert orch_mod.builder_tool_calls(outputs) == 1
    outputs[3] = _builder_response(2)
    assert orch_mod.builder_tool_calls(outputs) == 2


def test_builder_tool_calls_none_when_a_builder_response_has_no_messages(orch_mod):
    """A builder turn with no message structure makes the total
    unknowable, so the gate must not claim zero calls."""
    assert orch_mod.builder_tool_calls(["plan", "done"]) is None


# --- success path: settlement failure holds the delivery pending ---


def test_success_comment_failure_returns_settlement_pending(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch,
):
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    _successful_run(main_mod, ledger_mod, ledger, path, monkeypatch)
    comment = mock.Mock(side_effect=RuntimeError("gh down"))
    monkeypatch.setattr(main_mod, "comment_on_task_issue", comment)
    close = mock.Mock()
    monkeypatch.setattr(main_mod, "close_task_issue", close)
    monkeypatch.setattr(main_mod, "settlement_note_posted", mock.Mock(return_value=False))
    assert main_mod.run_one_task(config, ledger, "do the thing", issue_number=7) == 2
    assert main_mod.SETTLEMENT_PENDING == 2
    comment.assert_called_once()
    close.assert_not_called()
    events = [e["event"] for e in ledger.entries()]
    assert "task_finished" in events
    assert "task_failed" not in events and "task_stalled" not in events


def test_success_close_failure_returns_settlement_pending(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch,
):
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    _successful_run(main_mod, ledger_mod, ledger, path, monkeypatch)
    comment = mock.Mock(return_value="https://example/issues/7#issuecomment-1")
    monkeypatch.setattr(main_mod, "comment_on_task_issue", comment)
    close = mock.Mock(side_effect=RuntimeError("gh down"))
    monkeypatch.setattr(main_mod, "close_task_issue", close)
    monkeypatch.setattr(main_mod, "settlement_note_posted", mock.Mock(return_value=False))
    assert main_mod.run_one_task(config, ledger, "do the thing", issue_number=7) == 2
    comment.assert_called_once()
    close.assert_called_once_with(config.repo, 7)
    assert "task_finished" in [e["event"] for e in ledger.entries()]


def test_settle_task_issue_returns_none_when_no_issue(main_mod, config_mod):
    """A one-shot run has nothing to settle: None, not False, so
    the success path still returns 0."""
    config = make_config(config_mod)
    assert main_mod._settle_task_issue(config, None, "note", task="do the thing") is None


def test_settle_skips_repost_when_done_note_already_posted(
    main_mod, config_mod, monkeypatch,
):
    """Issue #450: a settlement retry after a failed close does not
    post the done note again — only the remaining effect runs."""
    config = make_config(config_mod)
    comment = mock.Mock()
    monkeypatch.setattr(main_mod, "comment_on_task_issue", comment)
    close = mock.Mock()
    monkeypatch.setattr(main_mod, "close_task_issue", close)
    monkeypatch.setattr(main_mod, "settlement_note_posted", mock.Mock(return_value=True))
    assert main_mod._settle_task_issue(
        config, 7, "note", pr_number=7, head_sha=HEAD,
    ) is True
    comment.assert_not_called()
    close.assert_called_once_with(config.repo, 7)


def test_settle_posts_note_when_not_yet_posted(main_mod, config_mod, monkeypatch):
    config = make_config(config_mod)
    comment = mock.Mock()
    monkeypatch.setattr(main_mod, "comment_on_task_issue", comment)
    close = mock.Mock()
    monkeypatch.setattr(main_mod, "close_task_issue", close)
    monkeypatch.setattr(main_mod, "settlement_note_posted", mock.Mock(return_value=False))
    assert main_mod._settle_task_issue(
        config, 7, "note", pr_number=7, head_sha=HEAD,
    ) is True
    comment.assert_called_once_with(config.repo, 7, "note")
    close.assert_called_once_with(config.repo, 7)


def test_settle_returns_false_when_marker_lookup_fails(main_mod, config_mod, monkeypatch):
    """A marker lookup failure is settlement not proven, not proof
    the note is absent: the delivery stays pending for a retry."""
    config = make_config(config_mod)
    comment = mock.Mock()
    monkeypatch.setattr(main_mod, "comment_on_task_issue", comment)
    close = mock.Mock()
    monkeypatch.setattr(main_mod, "close_task_issue", close)
    monkeypatch.setattr(
        main_mod, "settlement_note_posted",
        mock.Mock(side_effect=RuntimeError("gh down")),
    )
    assert main_mod._settle_task_issue(
        config, 7, "note", pr_number=7, head_sha=HEAD,
    ) is False
    comment.assert_not_called()
    close.assert_not_called()


# --- failure and stall paths ---


def test_failed_run_settlement_failure_returns_settlement_pending(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch,
):
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())

    async def _run(workflow, task, config, *, review, lessons,
                   diagnose=None, audit=None, comment=None):
        raise RuntimeError("workflow blew up")

    monkeypatch.setattr(main_mod, "run_task", _run)
    close = mock.Mock(side_effect=RuntimeError("gh down"))
    monkeypatch.setattr(main_mod, "close_task_issue", close)
    assert main_mod.run_one_task(config, ledger, "do the thing", issue_number=7) == 2
    close.assert_called_once()
    assert "task_failed" in [e["event"] for e in ledger.entries()]


def test_stall_settlement_failure_returns_settlement_pending(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch,
):
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())
    monkeypatch.setattr(main_mod, "run_task", mock.AsyncMock(return_value=["done"]))
    monkeypatch.setattr(main_mod, "report_stalled", mock.Mock())
    monkeypatch.setattr(main_mod, "stall_fix_source", lambda *a, **k: None)
    close = mock.Mock(side_effect=RuntimeError("gh down"))
    monkeypatch.setattr(main_mod, "close_task_issue", close)
    assert main_mod.run_one_task(config, ledger, "do the thing", issue_number=7) == 2
    assert "task_stalled" in [e["event"] for e in ledger.entries()]


def test_requeue_failure_returns_settlement_pending(
    main_mod, config_mod, ledger_mod, tmp_path, monkeypatch,
):
    path = str(tmp_path / "ledger.jsonl")
    config = make_config(config_mod, CREW_LEDGER_PATH=path)
    ledger = make_ledger(ledger_mod, tmp_path)
    monkeypatch.setattr(main_mod, "build_roles", lambda config: mock.Mock())

    async def _run(workflow, task, config, *, review, lessons,
                   diagnose=None, audit=None, comment=None):
        _snapshot(review, ledger, 7)
        ledger.record("review_sign_off", issue_number=42, pr_number=7,
                      verdict="changes_requested", head_sha=HEAD, notes="fix the test")
        return ["reviewed PR #7"]

    monkeypatch.setattr(main_mod, "run_task", _run)
    monkeypatch.setattr(
        main_mod, "requeue_task_issue", mock.Mock(side_effect=RuntimeError("gh down")),
    )
    assert main_mod.run_one_task(config, ledger, "do the thing", issue_number=42) == 2
    events = [e["event"] for e in ledger.entries()]
    assert "task_rework" not in events
    assert "task_stalled" not in events


# --- batch: pending deliveries are retried, not completed ---


def test_run_batch_leaves_settlement_pending_delivery_pending(
    main_mod, dispatch_mod, monkeypatch,
):
    _ledger(main_mod, monkeypatch)
    dispatcher, delivery = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    issue = {"number": 42, "title": "Do the thing", "body": "", "task": "Do the thing"}
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[issue]))
    monkeypatch.setattr(
        main_mod, "run_one_task", mock.Mock(return_value=main_mod.SETTLEMENT_PENDING),
    )
    assert main_mod.main(["--run-batch"]) == 0
    assert len(dispatcher.store.pending()) == 1


def test_settlement_pending_retries_on_next_batch(main_mod, dispatch_mod, monkeypatch):
    """A delivery whose settlement failed stays pending, and the
    next batch completes it once the run settles — without the
    batch treating the retry as a fresh failure."""
    _ledger(main_mod, monkeypatch)
    dispatcher, delivery = _dispatcher(dispatch_mod, monkeypatch, main_mod)
    issue = {"number": 42, "title": "Do the thing", "body": "", "task": "Do the thing"}
    monkeypatch.setattr(main_mod, "list_task_issues", mock.Mock(return_value=[issue]))
    run = mock.Mock(return_value=main_mod.SETTLEMENT_PENDING)
    monkeypatch.setattr(main_mod, "run_one_task", run)
    assert main_mod.main(["--run-batch"]) == 0
    assert len(dispatcher.store.pending()) == 1
    run.return_value = 0
    assert main_mod.main(["--run-batch"]) == 0
    assert dispatcher.store.pending() == []
