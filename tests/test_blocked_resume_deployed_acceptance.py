"""Blocked-task resume on a deployed path (issue #490).

```gherkin
Feature: A landed blocker resumes its closed stalled source
  Scenario: Blockers landed re-opens the source on the next deployed wake
    Given a closed stalled source whose blockers have all landed
    When the deployed reconcile runs
    Then the source is re-opened with the stalled label removed and an unblock note
  Scenario: An unlanded blocker leaves the source held
    Given a closed stalled source with a blocker closed without landing
    When the deployed reconcile runs
    Then the source stays closed and held, with a human-action report
  Scenario: The two-requeue cap still holds
    Given a closed stalled source already re-queued twice
    When the deployed reconcile runs
    Then it is not re-queued a third time
```

reconcile_blocked_tasks re-opens a closed stalled source once its
blockers have landed, but it was only called from _poll_tasks — the
local loop no deployed path runs. The startup-pull _reconcile (the
receiver's guarantee underneath the webhook, and the --reconcile
one-shot) now reconciles blocked tasks before listing open issues,
so a landed blocker re-opens its source and the same wake admits it.
Liveness cannot do this: it deliberately carries no GitHub
credential. The two-requeue cap and the human-action report are
unchanged; only where the reconcile runs changed. All GitHub and
Azure access is mocked; no network.
"""

from __future__ import annotations

import json
from unittest import mock

import pytest

from conftest import require_crew
from test_dispatch import MemoryStore

PROJECT_ENDPOINT = "https://foundry-gpt-vaxvu3c2.services.ai.azure.com/api/projects/crew"


@pytest.fixture
def main_mod():
    return require_crew("__main__")


@pytest.fixture
def feedback_mod():
    return require_crew("feedback")


@pytest.fixture
def dispatch_mod():
    return require_crew("dispatch")


@pytest.fixture(autouse=True)
def endpoint_env(monkeypatch):
    monkeypatch.setenv("FOUNDRY_PROJECT_ENDPOINT", PROJECT_ENDPOINT)
    monkeypatch.setenv("KEY_VAULT_URL", "https://kv-example.vault.azure.net/")
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setenv("CREW_GITHUB_USER_ID", "1")


@pytest.fixture
def blocked_source(main_mod, feedback_mod, dispatch_mod, tmp_path, monkeypatch):
    """A closed stalled source (#113) blocked by #130, with a crew-owned
    stall report (#200), behind a fake gh. The deployed reconcile is
    driven with the real reconcile_blocked_tasks — that is the point."""
    config = main_mod.CrewConfig(
        ledger_path=str(tmp_path / "ledger.jsonl"),
        deadline_iso="2099-01-01T00:00:00Z",
    )
    ledger = main_mod.Ledger(tmp_path / "ledger.jsonl")
    repo = config.repo
    source = dict(number=113, title="Source", body="Original body", state="closed",
                  labels=[{"name": name} for name in ("crew-task", "stalled", "bug")])
    blocker = dict(number=130, state="open", state_reason=None,
                   labels=[{"name": "crew-task"}],
                   repository_url=f"https://api.github.com/repos/{repo}")
    report = dict(number=200, title="[crew] Stalled: Source", state="open", labels=[],
                  body="<!-- crew-settlement: issue:113 -->\n\nTask stalled: Source",
                  user={"id": 1})
    settings = {"pr": "OPEN", "closing_prs": []}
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
            # Serves both _matching_reports and list_task_issues;
            # each caller filters to the rows it owns.
            result = [[row for row in (source, report) if row["state"] == "open"]]
        elif path == "/113/dependencies/blocked_by?per_page=100":
            result = [[blocker]]
        elif path == "/200/comments?per_page=100":
            result = [[{"user": {"id": 1}, "body": text} for text in comments]]
        elif path == "/130":
            result = blocker
        else:
            assert path == "/113", path
            if "PATCH" in cmd:
                if "state=open" in cmd:
                    source["state"] = "open"
                    source["labels"] = [{"name": arg.split("=", 1)[1]} for arg in cmd
                                        if arg.startswith("labels[]=")]
                source["body"] = next(arg[5:] for arg in cmd if arg.startswith("body="))
            result = source
        return json.dumps(result)

    def list_json(repo_arg, args):
        assert args[:2] == ["pr", "list"]
        assert args[args.index("--head") + 1] == "crew/task-130"
        return [{"number": 202, "state": settings["pr"], "baseRefName": "main",
                 "isCrossRepository": False}]

    def close(repo_arg, number, comment):
        assert number == 200 and report["state"] == "open"
        assert "Superseded" in comment and "/issues/113" in comment
        report["state"] = "closed"

    def comment(repo_arg, number, text):
        assert number == 200
        comments.append(text)

    monkeypatch.setattr(feedback_mod, "_run", gh)
    monkeypatch.setattr(feedback_mod, "_gh_json", list_json)
    monkeypatch.setattr(feedback_mod, "close_task_issue", close)
    monkeypatch.setattr(feedback_mod, "comment_on_task_issue", comment)
    # The real reconcile_blocked_tasks, reached through _reconcile.
    monkeypatch.setattr(main_mod, "reconcile_blocked_tasks",
                        feedback_mod.reconcile_blocked_tasks)

    store = MemoryStore()
    start = mock.Mock(return_value="execution-1")
    dispatcher = dispatch_mod.Dispatcher(store, start, lambda number: True)
    return config, ledger, dispatcher, source, blocker, report, settings, comments


def test_landed_blocker_reopens_source_on_deployed_reconcile(blocked_source, main_mod):
    """Blockers landed: the deployed reconcile re-opens the source,
    removes stalled, supersedes the report — and admits the re-opened
    source in the same wake."""
    config, ledger, dispatcher, source, blocker, report, settings, _ = blocked_source
    blocker.update(state="closed", state_reason="completed")
    settings["pr"] = "MERGED"
    assert main_mod._reconcile(config, ledger, dispatcher) == 0
    assert source["state"] == "open"
    assert source["labels"] == [{"name": "crew-task"}, {"name": "bug"}]
    assert source["body"].startswith("## Re-queue notes")
    assert "crew-unblock: 1; 130" in source["body"]
    assert report["state"] == "closed"
    # Admitted in the same wake: the reconcile ran before the listing.
    assert [row["Issue"] for row in dispatcher.store.pending()] == [113]
    dispatcher.start.assert_called_once()


def test_unlanded_blocker_leaves_source_held_on_deployed_reconcile(blocked_source, main_mod):
    """A blocker closed without landing: the source stays closed and
    held, the report gets the human-action note, nothing is admitted."""
    config, ledger, dispatcher, source, blocker, report, settings, comments = blocked_source
    blocker.update(state="closed", state_reason="not_planned")
    assert main_mod._reconcile(config, ledger, dispatcher) == 0
    assert source["state"] == "closed"
    assert {"name": "stalled"} in source["labels"]
    assert report["state"] == "open"
    [text] = comments
    assert "Human action needed" in text and "without landing" in text
    assert dispatcher.store.pending() == []
    dispatcher.start.assert_not_called()


def test_two_requeue_cap_holds_on_deployed_reconcile(blocked_source, main_mod):
    """Already re-queued twice: even with the blocker landed, the
    deployed reconcile does not re-queue a third time."""
    config, ledger, dispatcher, source, blocker, report, settings, comments = blocked_source
    blocker.update(state="closed", state_reason="completed")
    settings["pr"] = "MERGED"
    source["body"] += "\n<!-- crew-unblock: 2; 99 -->"
    assert main_mod._reconcile(config, ledger, dispatcher) == 0
    assert source["state"] == "closed"
    assert {"name": "stalled"} in source["labels"]
    assert report["state"] == "open"
    [text] = comments
    assert "Human action needed" in text and "two automatic re-queues" in text
    assert dispatcher.store.pending() == []
    dispatcher.start.assert_not_called()


def test_blocked_reconcile_failure_does_not_block_admission(
        blocked_source, main_mod, monkeypatch):
    """A failed blocked-task reconcile is best-effort, as in _poll_tasks:
    it warns and retries next wake instead of blocking admission of
    open work."""
    config, ledger, dispatcher, source, *_ = blocked_source
    source.update(state="open", labels=[{"name": "crew-task"}])
    monkeypatch.setattr(main_mod, "reconcile_blocked_tasks",
                        mock.Mock(side_effect=RuntimeError("gh down")))
    assert main_mod._reconcile(config, ledger, dispatcher) == 0
    assert [row["Issue"] for row in dispatcher.store.pending()] == [113]
    dispatcher.start.assert_called_once()
