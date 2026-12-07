"""Auto-rollback for deploys (scripts/rollback_watch.py).

After the deploy job verifies the new revision is ready, the watch
starts the smoke Job (crew --smoke) and waits for it to finish.
Health is the Job, not a replica and not a loop heartbeat: the
execution must Succeed AND a `smoke` ledger event must be in the
Table timestamped at or after the new revision was created. A failed
execution (or one that never finishes inside the watch window)
rolls the revision back; a Job that cannot be started, or a ledger
that cannot be read, fails loudly (exit 2) without rolling back.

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
    assert rw.has_heartbeat([_entry("smoke", _ts(6, 35, 17))], since)
    assert not rw.has_heartbeat([_entry("smoke", _ts(6, 33, 0))], since)
    fresh = _entry("heartbeat_poll", _ts(6, 35, 17)) | {"revision": "new"}
    stale = _entry("heartbeat_poll", _ts(6, 33, 0)) | {"revision": "new"}
    assert rw.has_heartbeat([fresh], since, "new")
    assert not rw.has_heartbeat([stale], since, "new")
    assert not rw.has_heartbeat([fresh], since, "other")
    # A stall record itself is not a heartbeat signal.
    assert not rw.has_heartbeat([_entry("task_stalled", _ts(6, 35, 17))], since)
    assert not rw.has_heartbeat([{"event": "task_started"}], since)
    assert not rw.has_heartbeat([], since)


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
    the real az. `job start` answers the execution name as JSON;
    each `job execution show` answers the next status in the
    sequence (the last one repeats)."""

    def __init__(
        self,
        execution_statuses: tuple[str, ...] = ("Running", "Succeeded"),
        ledger_text: str = "",
        created: str = "2026-11-20T06:34:02+00:00",
        table_url: str = "https://stexample.table.core.windows.net/CrewLedgerEvents",
        table_url_by_revision: dict[str, str] | None = None,
        revision_image: str = "ghcr.io/warni001/agent-crew:sha-abcdef0",
        fail_on: tuple[str, ...] = (),
        execution_name: str = "exec-1",
    ):
        self.execution_statuses = execution_statuses
        self.ledger_text = ledger_text
        self.created = created
        self.table_url = table_url
        self.table_url_by_revision = table_url_by_revision or {}
        self.revision_image = revision_image
        self.fail_on = fail_on
        self.execution_name = execution_name
        self.commands: list[list[str]] = []
        self._status_calls = 0

    def __call__(self, cmd: list[str]) -> str:
        self.commands.append(list(cmd))
        joined = " ".join(cmd)
        for needle in self.fail_on:
            if needle in joined:
                raise RuntimeError(f"fake az failure on {needle}")
        if "job start" in joined:
            return json.dumps({"name": self.execution_name}) + "\n"
        if "job execution show" in joined:
            status = self.execution_statuses[
                min(self._status_calls, len(self.execution_statuses) - 1)
            ]
            self._status_calls += 1
            return status + "\n"
        if "revision show" in joined:
            if "createdTime" in joined:
                return self.created + "\n"
            revision = cmd[cmd.index("--revision") + 1]
            url = self.table_url_by_revision.get(revision, self.table_url)
            return json.dumps({"image": self.revision_image, "url": url}) + "\n"
        if "revision activate" in joined or "revision deactivate" in joined:
            return ""
        raise AssertionError(f"unexpected command: {joined}")

    def rollback_commands(self) -> list[list[str]]:
        return [
            c
            for c in self.commands
            if "revision activate" in " ".join(c) or "revision deactivate" in " ".join(c)
        ]

    def job_start_commands(self) -> list[list[str]]:
        return [c for c in self.commands if "job start" in " ".join(c)]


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


class FlakyLedger:
    """A table factory that is also the table: the first `failures`
    entries() reads raise, later reads return the canned entries.
    Counts factory calls (one per fresh-ledger attempt) and reads."""

    def __init__(self, failures: int, entries: list[dict], error: Exception | None = None):
        self._failures_left = failures
        self._entries = entries
        self._error = error or RuntimeError("fake transient Table read failure")
        self.factory_calls = 0
        self.read_calls = 0

    def __call__(self, url: str):
        self.factory_calls += 1
        return self

    def entries(self) -> list[dict]:
        self.read_calls += 1
        if self._failures_left > 0:
            self._failures_left -= 1
            raise self._error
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


def test_watch_healthy_when_smoke_job_succeeds_and_writes_event(rw):
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(ledger_text=_ledger(_entry("smoke", _ts(6, 35, 17))))
    assert _watch(rw, runner, clock) == rw.EXIT_HEALTHY
    assert runner.rollback_commands() == []
    assert len(runner.job_start_commands()) == 1
    assert runner.job_start_commands()[0][-3:] == ["ca-agent-crew-smoke", "-o", "json"]
    # The smoke event predating the revision does not count.
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(ledger_text=_ledger(_entry("smoke", _ts(6, 33, 0))))
    assert _watch(rw, runner, clock) == rw.EXIT_CANNOT_VERIFY
    assert runner.rollback_commands() == []


def test_watch_running_execution_then_success_is_healthy(rw):
    # Running on the first status poll, Succeeded on the second:
    # the deploy stands, no rollback.
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(
        execution_statuses=("Running", "Succeeded"),
        ledger_text=_ledger(_entry("smoke", _ts(6, 35, 45))),
    )
    assert _watch(rw, runner, clock) == rw.EXIT_HEALTHY
    assert runner.rollback_commands() == []


def test_watch_failed_smoke_job_rolls_back(rw):
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(execution_statuses=("Failed",))
    assert _watch(rw, runner, clock) == rw.EXIT_ROLLED_BACK
    rollback = runner.rollback_commands()
    assert [c[3] for c in rollback] == ["activate", "deactivate"]
    assert rollback[0][-1] == "ca-agent-crew--deploy-1234567"
    assert rollback[1][3] == "deactivate"
    assert rollback[1][-1] == "ca-agent-crew--deploy-abcdef0"


def test_watch_smoke_job_timeout_rolls_back(rw):
    # The execution stays Running past the 60-second window: the new
    # revision cannot prove Foundry works, roll back. The token-unit
    # call should finish in a minute or two; 600 seconds in
    # production is a generous budget for it.
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(
        execution_statuses=("Running",),
        ledger_text=_ledger(_entry("smoke", _ts(6, 35, 17))),
    )
    assert _watch(rw, runner, clock) == rw.EXIT_ROLLED_BACK
    assert len(runner.rollback_commands()) == 2


def test_watch_smoke_job_succeeds_without_event_cannot_verify(rw):
    # The Job succeeded but wrote no smoke event: the write path (or
    # the read) is broken. Unverifiable, not healthy — and not a
    # rollback either, since the revision itself may be fine.
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(execution_statuses=("Succeeded",), ledger_text="")
    assert _watch(rw, runner, clock) == rw.EXIT_CANNOT_VERIFY
    assert runner.rollback_commands() == []


@pytest.mark.parametrize("error", [
    json.JSONDecodeError("Expecting value", "", 0),
    RuntimeError("Table read failed: Read timed out. (read timeout=4)"),
])
def test_watch_retries_transient_ledger_read_then_healthy(rw, error):
    # The two transient failures seen on real deploys: #239/#233, an
    # empty response failing json.loads, and #237, a 4s Table read
    # timeout — both after the smoke Job had already succeeded. The
    # watch retries the read instead of failing the deploy on the
    # first flake: probe + 3 attempts, 2 sleeps of poll_seconds.
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(ledger_text=_ledger(_entry("smoke", _ts(6, 35, 17))))
    flaky = FlakyLedger(
        failures=2,
        entries=[_entry("smoke", _ts(6, 35, 17))],
        error=error,
    )
    assert _watch(rw, runner, clock, table_factory=flaky) == rw.EXIT_HEALTHY
    assert runner.rollback_commands() == []
    assert flaky.factory_calls == 4  # startup probe + 3 read attempts
    assert flaky.read_calls == 3
    # One 30s poll sleep (Running -> Succeeded) + two 30s retry sleeps.
    assert clock.now() == _ts(6, 36, 30)


def test_watch_gives_up_after_repeated_ledger_read_failures(rw):
    # Every read fails: still exit 2, no rollback — but only after
    # all 3 attempts, not on the first flake.
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(ledger_text=_ledger(_entry("smoke", _ts(6, 35, 17))))
    flaky = FlakyLedger(failures=99, entries=[])
    assert _watch(rw, runner, clock, table_factory=flaky) == rw.EXIT_CANNOT_VERIFY
    assert runner.rollback_commands() == []
    assert flaky.factory_calls == 4
    assert flaky.read_calls == 3
    assert clock.now() == _ts(6, 36, 30)


def test_watch_cannot_start_smoke_job_cannot_verify(rw):
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(fail_on=("job start",))
    assert _watch(rw, runner, clock) == rw.EXIT_CANNOT_VERIFY
    assert runner.rollback_commands() == []
    # The start was attempted once and failed; nothing else ran.
    assert len(runner.job_start_commands()) == 1


def test_watch_unreadable_ledger_fails_loud_without_rollback(rw):
    # The Table cannot be read (no Table Data Reader yet): the smoke
    # event is unverifiable. Rolling back on that signal would revert
    # healthy deploys, so the watch fails loudly (exit 2) and touches
    # nothing.
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner()

    def _unreadable(url):
        raise RuntimeError("fake Table read failure")

    assert _watch(rw, runner, clock, table_factory=_unreadable) == rw.EXIT_CANNOT_VERIFY
    assert runner.rollback_commands() == []


def test_watch_revision_without_table_ledger_cannot_verify(rw):
    # The new revision runs the placeholder image, so it has no Table
    # ledger: the watch cannot verify it (exit 2), no rollback. A
    # Table ledger is mandatory, and a missing one is a failure, not
    # an empty history.
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(revision_image="containerapps-helloworld")
    assert _watch(rw, runner, clock) == rw.EXIT_CANNOT_VERIFY
    assert runner.rollback_commands() == []


def test_watch_previous_revision_on_another_table_cannot_roll_back(rw):
    # The previous revision does not use the same Table ledger, so
    # the rollback target is not the last good state of this ledger:
    # fail loudly instead of guessing.
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(
        execution_statuses=("Failed",),
        table_url_by_revision={
            "ca-agent-crew--deploy-1234567": "https://stother.table.core.windows.net/CrewLedgerEvents",
        },
    )
    assert _watch(rw, runner, clock) == rw.EXIT_CANNOT_VERIFY
    assert runner.rollback_commands() == []


def test_watch_no_previous_revision_cannot_roll_back(rw):
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(execution_statuses=("Failed",), ledger_text="")
    assert rw.watch(
        "rg-agent-crew", "ca-agent-crew",
        "ca-agent-crew--deploy-abcdef0", "",
        watch_seconds=60, poll_seconds=30,
        runner=runner, sleep=clock.sleep, now=clock.now,
    ) == rw.EXIT_CANNOT_VERIFY
    assert runner.commands == []


def test_watch_previous_equals_new_cannot_roll_back(rw):
    clock = FakeClock(_ts(6, 35, 0))
    runner = FakeRunner(execution_statuses=("Failed",), ledger_text="")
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
        execution_statuses=("Failed",), ledger_text="", fail_on=("revision activate",)
    )
    assert _watch(rw, runner, clock) == rw.EXIT_ROLLED_BACK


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
    # The watch runs after the new revision is verified landed.
    assert workflow.index("Verify the new revision landed") < workflow.index(
        "rollback_watch.py"
    )
    # A re-run must mint a new revision, not collide with the first
    # attempt's suffix: the suffix carries the run attempt number
    # (Nov 27: re-runs failed with 'revision with suffix
    # deploy-<sha> already exists').
    assert 'SUFFIX="deploy-$SHORT_SHA-a$GITHUB_RUN_ATTEMPT"' in workflow
    assert '--revision-suffix deploy-"$SHORT_SHA"' not in workflow


def test_bicep_no_legacy_blob_ledger_read_grant():
    # The legacy blob-ledger read grant (Storage Blob Data Reader
    # 2a2b9908-6ea1-4ae2-8e65-a410df84e7d1, deployLedgerReadAccess) was
    # removed Dec 6, 2026 after the live assignment was deleted as
    # Owner: the ledger moved to Table Storage and the watch reads the
    # `smoke` event from the Table (see
    # test_bicep_declares_ledger_table_and_grants). The deploy SP
    # parameter stays — deployTableAccess still uses it.
    bicep = (ROOT / "infra" / "main.bicep").read_text()
    assert "deployServicePrincipalId" in bicep
    assert "2a2b9908-6ea1-4ae2-8e65-a410df84e7d1" not in bicep
    assert "storageBlobDataReaderRoleId" not in bicep
    assert "deployLedgerReadAccess" not in bicep
    assert "crewLedgerAccess" not in bicep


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


def test_bicep_declares_the_jobs_and_the_receiver():
    # The event-driven trigger (#213): the app is a receiver at 0
    # replicas with ingress on, and two Jobs share its image — the
    # manual work Job (crew --run-batch) and the scheduled liveness
    # Job (crew --liveness). The watch starts the work Job as the
    # deploy smoke test, so its name is the watch's default.
    bicep = (ROOT / "infra" / "main.bicep").read_text()
    assert "Microsoft.App/jobs@2024-03-01" in bicep
    assert "crewJobName" in bicep
    assert "livenessJobName" in bicep
    assert "'--run-batch'" in bicep
    assert "'--liveness'" in bicep
    assert "minReplicas: 0" in bicep
    assert "external: true" in bicep
    assert "CREW_WEBHOOK_SECRET" in bicep
    assert "github-webhook-secret" in bicep
