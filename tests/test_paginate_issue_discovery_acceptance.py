"""Paginated issue discovery (issue #489).

list_task_issues fetched open issues with `gh issue list --limit 100`
and no pagination, so past 100 open issues the oldest fell out of the
list — and _run_batch completes a delivery whose issue is absent from
the list as stale, dropping live work without a run. Discovery now
pages through the REST issues endpoint the way the other discovery
in feedback.py already does, so absence means the issue is gone.

The fake `gh` below emulates both transports faithfully: `issue list`
honours its --limit cap, `api --paginate` returns every page slurped.
All GitHub and Azure access is mocked; no network.
"""

from __future__ import annotations

import json
from unittest import mock
from uuid import uuid4

import pytest

from conftest import require_crew
from test_dispatch import MemoryStore

PROJECT_ENDPOINT = "https://foundry-gpt-vaxvu3c2.services.ai.azure.com/api/projects/crew"
REPO = "warni001/agent-crew"


@pytest.fixture
def main_mod():
    return require_crew("__main__")


@pytest.fixture
def feedback_mod():
    return require_crew("feedback")


@pytest.fixture
def dispatch_mod():
    return require_crew("dispatch")


def _row(number, *, labels=("crew-task",), body="", pull_request=False):
    row = {
        "number": number,
        "title": f"Do the thing {number}",
        "body": body,
        "labels": [{"name": name} for name in labels],
    }
    if pull_request:
        row["pull_request"] = {"url": f"https://api.github.com/repos/{REPO}/pulls/{number}"}
    return row


def _gh_stdout(rows_newest_first, cmd):
    """What real `gh` would print for this command, cap and all."""
    if cmd[1:3] == ["issue", "list"]:
        limit = int(cmd[cmd.index("--limit") + 1]) if "--limit" in cmd else 30
        return json.dumps(rows_newest_first[:limit])
    if cmd[1] == "api":
        if "--paginate" in cmd:
            pages = [rows_newest_first[i:i + 100]
                     for i in range(0, len(rows_newest_first), 100)]
            return json.dumps(pages or [[]])
        return json.dumps(rows_newest_first[:100])
    raise AssertionError(f"unexpected gh call: {cmd}")


def _install_fake_gh(feedback_mod, monkeypatch, rows_newest_first):
    """Emulate `gh` at both seams discovery has used: the direct
    subprocess call and feedback._run."""
    monkeypatch.setattr(
        feedback_mod, "_run",
        lambda cmd, **_kwargs: _gh_stdout(rows_newest_first, cmd))
    monkeypatch.setattr(
        feedback_mod.subprocess, "run",
        lambda cmd, **_kwargs: mock.Mock(
            returncode=0, stdout=_gh_stdout(rows_newest_first, cmd), stderr=""))


def _rows(count):
    """`count` open crew-task issues, newest first as GitHub returns them."""
    return [_row(n) for n in range(count, 0, -1)]


def test_more_than_100_open_issues_are_all_listed_oldest_first(feedback_mod, monkeypatch):
    _install_fake_gh(feedback_mod, monkeypatch, _rows(150))
    rows = feedback_mod.list_task_issues(REPO)
    assert [r["number"] for r in rows] == list(range(1, 151))


def test_pull_requests_and_null_bodies_are_handled(feedback_mod, monkeypatch):
    # The REST issues endpoint returns pull requests alongside issues
    # and null bodies; neither may leak into the task queue.
    rows = [
        _row(3, pull_request=True),
        _row(2, body=None),
        _row(1),
    ]
    _install_fake_gh(feedback_mod, monkeypatch, rows)
    listed = feedback_mod.list_task_issues(REPO)
    assert [r["number"] for r in listed] == [1, 2]
    assert listed[1]["body"] == ""
    assert listed[1]["task"] == "Do the thing 2"


# --- _run_batch: absence from the list completes a delivery as stale ---


@pytest.fixture(autouse=True)
def endpoint_env(monkeypatch):
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", PROJECT_ENDPOINT)
    monkeypatch.setenv("KEY_VAULT_URL", "https://kv-example.vault.azure.net/")
    monkeypatch.setenv("GITHUB_TOKEN", "token")


@pytest.fixture(autouse=True)
def batch_mocks(main_mod, monkeypatch):
    monkeypatch.setattr(main_mod, "ensure_task_branch", lambda branch, ledger_path: branch)
    monkeypatch.setattr(main_mod, "_init_spend", mock.Mock())
    monkeypatch.setattr(main_mod, "run_one_task", mock.Mock(return_value=0))
    monkeypatch.setattr(main_mod, "task_issue_runnable", mock.Mock(return_value=True))
    monkeypatch.setattr(main_mod, "reconcile_blocked_tasks", mock.Mock())
    monkeypatch.setattr(main_mod, "spent_usd", lambda: 0.0)
    ledger = mock.Mock(spec=main_mod.TableLedger)
    monkeypatch.setattr(main_mod, "build_ledger", mock.Mock(return_value=ledger))


def _batch_with_delivery(dispatch_mod, main_mod, monkeypatch, number):
    """A real Dispatcher on the in-memory store, one admitted delivery."""
    store = MemoryStore()
    dispatcher = dispatch_mod.Dispatcher(store, mock.Mock(return_value="execution-1"),
                                        lambda _n: True)
    delivery = str(uuid4())
    assert dispatcher.admit(delivery, number)
    assert dispatcher.start_current(delivery)
    monkeypatch.setattr(main_mod, "build_dispatcher", mock.Mock(return_value=dispatcher))
    return dispatcher


def test_delivery_past_the_old_cap_is_run_not_completed_stale(
        main_mod, feedback_mod, dispatch_mod, monkeypatch):
    # Issue 1 is the oldest of 150 open issues: beyond the newest 100,
    # so the capped list never contained it and its delivery was
    # completed as stale without running.
    _install_fake_gh(feedback_mod, monkeypatch, _rows(150))
    dispatcher = _batch_with_delivery(dispatch_mod, main_mod, monkeypatch, 1)
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_called_once_with(
        mock.ANY, mock.ANY, "Do the thing 1", issue_number=1
    )
    assert dispatcher.store.pending() == []


def test_closed_issue_delivery_is_still_completed_stale(
        main_mod, feedback_mod, dispatch_mod, monkeypatch):
    # Issue 999 has closed: it is absent from the open list, so its
    # delivery is completed without running the task, as before.
    _install_fake_gh(feedback_mod, monkeypatch, _rows(3))
    dispatcher = _batch_with_delivery(dispatch_mod, main_mod, monkeypatch, 999)
    assert main_mod.main(["--run-batch"]) == 0
    main_mod.run_one_task.assert_not_called()
    assert dispatcher.store.pending() == []
