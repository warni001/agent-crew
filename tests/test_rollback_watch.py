"""Auto-rollback for deploys (scripts/rollback_watch.py).

A bad crew change that passes tests ships via auto-deploy, and the loop
is the thing that broke — so it cannot repair itself. The watch step
after deploy must roll back to the last good revision when the new one
crash-loops or goes silent, and fail loudly without rolling back when
it cannot verify the signals at all.

The script is loaded from its file (scripts/ is not a package); az
and the Table read are faked through the runner and a fake table,
and the clock is faked so no test ever sleeps.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "rollback_watch.py"


def _load_script():
    spec = importlib.util.spec_from_file_location("rollback_watch", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def rw():
    return _load_script()


def _ts(hour: int = 6, minute: int = 35, second: int = 0) -> datetime:
    return datetime(2026, 11, 20, hour, minute, second, tzinfo=timezone.utc)


def _entry(event: str, ts: datetime) -> dict:
    return {"ts": ts.isoformat(), "event": event}


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def test_parse_ts_accepts_z_and_offset(rw):
    assert rw.parse_ts("2026-11-20T06:35:17+00:00") == _ts(6, 35, 17)
    assert rw.parse_ts("2026-11-20T06:35:17Z") == _ts(6, 35, 17)
    assert rw.parse_ts("garbage") is None
    assert rw.parse_ts(None) is None
    assert rw.parse_ts(123) is None


def test_has_heartbeat_counts_only_listed_events_after_since(rw):
    since = _ts(6, 34, 2)
    assert rw.has_heartbeat([_entry("task_started", _ts(6, 35, 17))], since)
    assert rw.has_heartbeat([_entry("task_finished", _ts(6, 35, 17))], since)
    assert rw.has_heartbeat([_entry("spend", _ts(6, 35, 17))], since)
    assert not rw.has_heartbeat([_entry("task_started", _ts(6, 33, 0))], since)
    fresh = _entry("heartbeat_poll", _ts(6, 35, 17)) | {"revision": "new"}
    stale = _entry("heartbeat_poll", _ts(6, 33, 0)) | {"revision": "new"}
    assert rw.has_heartbeat([fresh], since, "new")
    assert not rw.has_heartbeat([stale], since, "new")
    assert not rw.has_heartbeat([fresh], since, "other")
    # A stall record itself is not a heartbeat signal.
    assert not rw.has_heartbeat([_entry("task_stalled", _ts(6, 35, 17))], since)
    assert not rw.has_heartbeat([{"event": "task_started"}], since)
    assert not rw.has_heartbeat([], since)


def test_replica_running_needs_a_running_replica(rw):
    assert rw.replica_running(["Running"])
    assert rw.replica_running(["Terminated", "Running"])
    assert not rw.replica_running(["Failed"])
    assert not rw.replica_running(["Terminated"])
    assert not rw.replica_running([])


@pytest.mark.parametrize(
    "running,heartbeat,queued,expected",
    [
        (True, True, True, "healthy"),
        (True, True, False, "healthy"),
        (False, True, True, "crash-loop"),
        (False, False, True, "crash-loop"),
        (True, False, True, "silent"),
        # Idle loop: running, no heartbeat, nothing queued — healthy,
        # not silent. This is the Nov 21 e9fb0a4 rollback: the crew
        # had no task (its only task was settled in the ledger), so
        # no heartbeat, and the old watch rolled back a good deploy.
        (True, False, False, "healthy"),
    ],
)
def test_decide_matrix(rw, running, heartbeat, queued, expected):
    assert rw.decide(running, heartbeat, queued) == expected


def test_decide_defaults_to_queued(rw):
    # Callers that do not pass queued keep the old strict behaviour.
    assert rw.decide(True, False) == "silent"
    assert rw.decide(True, True) == "healthy"


def test_has_queued_task_default_task_unsettled(rw):
    # Empty ledger, no Done issues: the default task is queued.
    runner = FakeRunner()
    assert rw.has_queued_task(runner, "warni001/agent-crew", [])


def test_has_queued_task_idle_when_default_settled_and_no_open_tasks(rw):
    # Default task covered by a Done issue, no open crew-task issues:
    # nothing queued, an idle loop is healthy.
    done = json.dumps([{"title": "[crew] Done: " + rw.DEFAULT_TASK}])
    runner = FakeRunner(done_issues_json=done)
    assert not rw.has_queued_task(runner, "warni001/agent-crew", [])


def test_has_queued_task_open_unsettled_issue_is_queued(rw):
    done = json.dumps([{"title": "[crew] Done: " + rw.DEFAULT_TASK}])
    task = json.dumps([{
        "number": 48, "title": "Merge the approved open PRs",
        "body": "Several PRs are open.",
    }])
    runner = FakeRunner(done_issues_json=done, task_issues_json=task)
    assert rw.has_queued_task(runner, "warni001/agent-crew", [])


def test_has_queued_task_settled_issue_is_not_queued(rw):
    # The issue's task text is in the ledger as stalled: settled,
    # even though the issue is still open and crew-task labelled.
    # Removing the label alone does not re-queue it; refining the
    # issue (changing the task text) does.
    done = json.dumps([{"title": "[crew] Done: " + rw.DEFAULT_TASK}])
    task = json.dumps([{
        "number": 48, "title": "Merge the approved open PRs",
        "body": "Several PRs are open.",
    }])
    task_text = "Merge the approved open PRs\n\nSeveral PRs are open."
    ledger = _ledger({"event": "task_stalled", "task": task_text, "ts": "2026-11-21T17:39:08+00:00"})
    runner = FakeRunner(done_issues_json=done, task_issues_json=task)
    entries = [json.loads(line) for line in ledger.splitlines() if line.strip()]
    assert not rw.has_queued_task(runner, "warni001/agent-crew", entries)


# ---------------------------------------------------------------------------
# Fake az runner + fake clock
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, start: datetime):
        self.current = start

    def now(self) -> datetime:
        return self.current

    def sleep(self, seconds: int) -> None:
        self.current += timedelta(seconds=seconds)


class FakeRunner:
    """Canned az responses; records every command. The revision show
    answers the created time as TSV and the Table URL as JSON, like
    the real az. Also answers `gh issue list` for the queued-task
    check: done issues and open crew-task issues, as JSON."""

    def __init__(
        self,
        replica_states: str = "Running",
        ledger_text: str = "",
        created: str = "2026-11-20T06:34:02+00:00",
        table_url: str = "https://stexample.table.core.windows.net/CrewLedgerEvents",
        revision_image: str = "ghcr.io/warni001/agent-crew:sha-abcdef0",
        fail_on: tuple[str, ...] = (),
        done_issues_json: str = "[]",
        task_issues_json: str = "[]",
    ):
        self.replica_states = replica_states
        self.ledger_text = ledger_text
        self.created = created
        self.table_url = table_url
        self.revision_image = revision_image
        self.fail_on = fail_on
        self.done_issues_json = done_issues_json
        self.task_issues_json = task_issues_json
        self.commands: list[list[str]] = []

    def __call__(self, cmd: list[str]) -> str:
        self.commands.append(list(cmd))
        joined = " ".join(cmd)
        for needle in self.fail_on:
            if needle in joined:
                raise RuntimeError(f"fake az failure on {needle}")
        if "revision show" in joined:
            if "createdTime" in joined:
                return self.created + "\n"
            return json.dumps({"image": self.revision_image, "url": self.table_url}) + "\n"
        if "replica list" in joined:
            return self.replica_states + "\n"
        if "revision activate" in joined or "revision deactivate" in joined:
            return ""
        if "issue list" in joined and "--search" in joined:
            return self.done_issues_json
        if "issue list" in joined and "--label" in joined:
            return self.task_issues_json
        raise AssertionError(f"unexpected command: {joined}")

    def rollback_commands(self) -> list[list[str]]:
        return [
            c
            for c in self.commands
            if "revision activate" in " ".join(c) or "revision deactivate" in " ".join(c)
        ]


def _ledger(*entries: dict) -> str:
    return "".join(json.dumps(e) + "\n" for e in entries)


class FakeTable:
    """Canned Table ledger: entries() returns the parsed ledger text."""

    def __init__(self, ledger_text: str = ""):
        self._entries = [
            json.loads(line) for line in ledger_text.splitlines() if line.strip()
        ]

    def entries(self) -> list[dict]:
        return list(self._entries)


def _watch(rw, runner, clock, table_factory=None, **kwargs):
    if table_factory is None:
        table_factory = lambda url: FakeTable(runner.ledger_text)
    return rw.watch(
        "rg-agent-crew",
        "ca-agent-crew",
        "ca-agent-crew--deploy-abcdef0",
        "ca-agent-crew--deploy-1234567",
        watch_seconds=60,
        poll_seconds=30,
        runner=runner,
        sleep=clock.sleep,
        now=clock.now,
        table_factory=table_factory,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# Watch outcomes
# ---------------------------------------------------------------------------


def test_watch_healthy_when_running_and_heartbeat(rw):
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(ledger_text=_ledger(_entry("task_started", _ts(6, 35, 17))))
    assert _watch(rw, runner, clock) == rw.EXIT_HEALTHY
    assert runner.rollback_commands() == []


@pytest.mark.parametrize(("fields", "healthy"), [
    pytest.param({"revision": "ca-agent-crew--deploy-abcdef0"}, True, id="matching"),
    pytest.param({"revision": "ca-agent-crew--deploy-1234567"}, False, id="other"),
    pytest.param({}, False, id="missing"),
])
def test_watch_requires_matching_revision_for_heartbeat_poll(rw, fields, healthy):
    clock = FakeClock(_ts(6, 35, 17))
    runner = FakeRunner(
        ledger_text=_ledger(_entry("heartbeat_poll", clock.now()) | fields),
        done_issues_json=json.dumps([{"title": "[crew] Done: " + rw.DEFAULT_TASK}]),
        task_issues_json=json.dumps([{"number": 48, "title": "Follow up", "body": ""}]),
    )
    result = _watch(rw, runner, clock)
    if healthy:
        assert result == rw.EXIT_HEALTHY
        assert runner.rollback_commands() == []
    else:
        assert result == rw.EXIT_ROLLED_BACK
        assert [(c[3], c[-1]) for c in runner.rollback_commands()] == [
            ("activate", "ca-agent-crew--deploy-1234567"),
            ("deactivate", "ca-agent-crew--deploy-abcdef0"),
        ]


def test_watch_crash_loop_rolls_back(rw):
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(replica_states="Failed", ledger_text="")
    assert _watch(rw, runner, clock) == rw.EXIT_ROLLED_BACK
    rollback = runner.rollback_commands()
    assert [c[3] for c in rollback] == ["activate", "deactivate"]
    assert rollback[0][-1] == "ca-agent-crew--deploy-1234567"
    assert rollback[1][3] == "deactivate"
    assert rollback[1][-1] == "ca-agent-crew--deploy-abcdef0"


def test_watch_silent_rolls_back(rw):
    clock = FakeClock(_ts(6, 35, 0))
    # Running replica, but the only ledger event predates the revision.
    # The default task is unsettled, so work is queued: silence means
    # the loop is not doing it, roll back.
    runner = FakeRunner(
        replica_states="Running",
        ledger_text=_ledger(_entry("task_started", _ts(6, 33, 0))),
    )
    assert _watch(rw, runner, clock) == rw.EXIT_ROLLED_BACK
    assert len(runner.rollback_commands()) == 2


def test_watch_idle_with_no_queued_task_is_healthy(rw):
    # Running replica, no heartbeat, but nothing is queued: the default
    # task is covered by a Done issue and no crew-task issue is open.
    # An idle loop is healthy, not silent — no rollback. This is the
    # Nov 21 e9fb0a4 case, where the old watch rolled back a good
    # deploy because the crew's only task was settled in the ledger.
    clock = FakeClock(_ts(6, 35, 0))
    done = json.dumps([{"title": "[crew] Done: " + rw.DEFAULT_TASK}])
    runner = FakeRunner(
        replica_states="Running",
        ledger_text="",
        done_issues_json=done,
        task_issues_json="[]",
    )
    assert _watch(rw, runner, clock) == rw.EXIT_HEALTHY
    assert runner.rollback_commands() == []


def test_watch_late_heartbeat_recovers(rw):
    # Silent on the first polls, then a heartbeat appears before the
    # window ends: the deploy stands, no rollback.
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(replica_states="Running")

    class LateTable(FakeTable):
        def __init__(self):
            super().__init__("")
            self.calls = 0

        def entries(self):
            self.calls += 1
            if self.calls >= 2:
                return [_entry("spend", _ts(6, 35, 45))]
            return []

    assert _watch(rw, runner, clock, table_factory=lambda url: LateTable()) == rw.EXIT_HEALTHY
    assert runner.rollback_commands() == []


def test_open_table_malformed_url_raises(rw):
    # A URL that is not an Azure Table URL fails the startup probe
    # and fails loudly as a plain RuntimeError for the watch's
    # except clause — never an empty ledger.
    with pytest.raises(RuntimeError):
        rw.open_table("https://example.com/not-a-table")


def test_open_table_imports_crew_when_run_from_elsewhere(tmp_path):
    # The workflow runs `python3 scripts/rollback_watch.py`, which puts
    # scripts/ — not the repo root — on sys.path. open_table must still
    # find crew.ledger. Nov 30: ModuleNotFoundError failed the deploy
    # job on the #181 and #182 merges.
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    code = (
        "import sys; sys.path.insert(0, %r); "
        "from rollback_watch import open_table; "
        "open_table('not-a-table-url')"
        % str(SCRIPT.parent)
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert "ModuleNotFoundError" not in proc.stderr
    assert "RuntimeError" in proc.stderr


def test_open_table_probe_failure_raises(rw, monkeypatch):
    # A Table that cannot be reached (auth, network, missing table)
    # fails loudly instead of returning an empty ledger.
    import crew.ledger

    def _boom(url, **kwargs):
        raise crew.ledger.TableError("fake Table probe failure")

    monkeypatch.setattr(crew.ledger, "TableLedger", _boom)
    with pytest.raises(RuntimeError, match="fake Table probe failure"):
        rw.open_table("https://stexample.table.core.windows.net/CrewLedgerEvents")


def test_watch_revision_without_table_ledger_cannot_verify(rw):
    # The new revision runs the placeholder image, so it has no Table
    # ledger: the watch cannot verify it (exit 2), no rollback. The
    # old blob behaviour (a missing blob means an empty ledger, and
    # an idle loop is healthy) does not carry over — a Table ledger
    # is mandatory, and a missing one is a failure, not an empty
    # history.
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(revision_image="containerapps-helloworld")
    assert _watch(rw, runner, clock) == rw.EXIT_CANNOT_VERIFY
    assert runner.rollback_commands() == []


def test_watch_unreadable_ledger_fails_loud_without_rollback(rw):
    # The Table cannot be read (no Table Data Reader yet): the
    # heartbeat is unverifiable. Rolling back on that signal would
    # revert healthy deploys, so the watch fails loudly (exit 2) and
    # touches nothing.
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner()

    def _unreadable(url):
        raise RuntimeError("fake Table read failure")

    assert _watch(rw, runner, clock, table_factory=_unreadable) == rw.EXIT_CANNOT_VERIFY
    assert runner.rollback_commands() == []


def test_watch_no_previous_revision_cannot_roll_back(rw):
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(replica_states="Failed", ledger_text="")
    assert rw.watch(
        "rg-agent-crew", "ca-agent-crew",
        "ca-agent-crew--deploy-abcdef0", "",
        watch_seconds=60, poll_seconds=30,
        runner=runner, sleep=clock.sleep, now=clock.now,
    ) == rw.EXIT_CANNOT_VERIFY
    assert runner.commands == []


def test_watch_previous_equals_new_cannot_roll_back(rw):
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(replica_states="Failed", ledger_text="")
    assert rw.watch(
        "rg-agent-crew", "ca-agent-crew",
        "ca-agent-crew--deploy-abcdef0", "ca-agent-crew--deploy-abcdef0",
        watch_seconds=60, poll_seconds=30,
        runner=runner, sleep=clock.sleep, now=clock.now,
    ) == rw.EXIT_CANNOT_VERIFY
    assert runner.commands == []


def test_watch_rollback_failure_still_exits_rolled_back(rw):
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(
        replica_states="Failed", ledger_text="", fail_on=("revision activate",)
    )
    assert _watch(rw, runner, clock) == rw.EXIT_ROLLED_BACK


# ---------------------------------------------------------------------------
# Wiring: workflow + bicep
# ---------------------------------------------------------------------------


def test_deploy_workflow_records_last_good_and_watches():
    workflow = (ROOT / ".github" / "workflows" / "crew-image.yml").read_text()
    assert "Record the last good revision" in workflow
    assert "latestReadyRevisionName" in workflow
    assert "rollback_watch.py" in workflow
    assert "--previous-revision" in workflow
    assert "steps.last-good.outputs.revision" in workflow
    # The record step must run before the update mints the new revision.
    assert workflow.index("Record the last good revision") < workflow.index(
        "Update the Container App"
    )
    # The watch runs after the new revision is verified ready.
    assert workflow.index("Verify the new revision is ready") < workflow.index(
        "rollback_watch.py"
    )
    # A re-run must mint a new revision, not collide with the first
    # attempt's suffix: the suffix carries the run attempt number
    # (Nov 27: re-runs failed with 'revision with suffix
    # deploy-<sha> already exists').
    assert 'SUFFIX="deploy-$SHORT_SHA-a$GITHUB_RUN_ATTEMPT"' in workflow
    assert '--revision-suffix deploy-"$SHORT_SHA"' not in workflow


def test_bicep_grants_deploy_sp_ledger_read():
    # Storage Blob Data Reader (2a2b9908-6ea1-4ae2-8e65-a410df84e7d1)
    # on the ledger storage account, conditional on the deploy SP's
    # object ID — without it the watch cannot read the heartbeat.
    bicep = (ROOT / "infra" / "main.bicep").read_text()
    assert "deployServicePrincipalId" in bicep
    assert "2a2b9908-6ea1-4ae2-8e65-a410df84e7d1" in bicep
    assert "storageBlobDataReaderRoleId" in bicep


def test_bicep_declares_ledger_table_and_grants():
    # Table Data Contributor (0a9a7e1f-...) for the container app
    # identity and Table Data Reader (76199698-...) for the deploy SP,
    # both scoped to the CrewLedgerEvents table the bicep declares,
    # with the Table URL wired into the app as CREW_LEDGER_TABLE_URL.
    bicep = (ROOT / "infra" / "main.bicep").read_text()
    assert "CrewLedgerEvents" in bicep
    assert "0a9a7e1f-b9d0-4cc4-a60d-0319b160aaa3" in bicep
    assert "76199698-9eea-4c19-bc75-cec21354c6b6" in bicep
    assert "CREW_LEDGER_TABLE_URL" in bicep
