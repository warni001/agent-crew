#!/usr/bin/env python3
"""Watch a new Container Apps revision after deploy; roll it back if unhealthy.

A bad crew change that passes tests ships via auto-deploy, and the
crew cannot repair itself. This is the safety net: after the deploy
it starts the smoke Job (crew --smoke) against the new revision and
waits for it to finish. The smoke Job makes one token unit of work
— a single small model call, retries off — and writes a `smoke`
ledger event when the call comes back 200, or 429 (a live endpoint
enforcing quota, not a broken revision).

Health is the smoke Job, not a replica and not a loop heartbeat:
- the Job execution Succeeded AND a `smoke` event is in the Table
  ledger timestamped at or after the new revision was created.
- the execution Failed (or never finishes inside the watch window)
  means the new revision cannot prove Foundry works: roll back.
- the Job cannot be started, or the ledger cannot be read, means
  the deploy is unverifiable: fail loudly (exit 2) without rolling
  back. Rolling back on an unverifiable signal would revert healthy
  deploys (e.g. the deploy SP has no Storage Table Data Reader yet).
  A transient ledger read is retried first (3 attempts, a fresh
  ledger each time) — three straight deploys failed the watch on a
  single transient read (#237: 4s read timeout; #239/#233: empty
  response failing json.loads).

Exit codes: 0 healthy (deploy stands), 1 unhealthy and rolled back,
2 cannot verify (no previous revision to roll back to, the smoke Job
could not be started, or the ledger could not be read) — no rollback
happens on 2, the failure is loud instead of guessing.

Prerequisite: whoever runs this needs Storage Table Data Reader on
the ledger table (to read the smoke event) and the Job start
permission on the Job. The bicep grants the deploy service
principal Table Data Reader on the table when
`deployServicePrincipalId` is set (deploy.sh passes it), and the
deploy service principal is Contributor on the resource group, which
covers the Job start. If either is missing the watch fails loudly
(exit 2) instead of rolling back — a missing read is unverifiable,
not a broken revision.

Limitations (shortcut: one level of rollback): if the previous
revision is also bad, this does not help — a human still has to
intervene.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

# The workflow runs this as `python3 scripts/rollback_watch.py`, which puts
# scripts/ — not the repo root — on sys.path, so the `from crew.ledger
# import ...` in open_table fails with ModuleNotFoundError in the runner
# (Nov 30: the deploy job failed on the #181 and #182 merges). Add the
# repo root so the script works wherever it is run from.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

HEARTBEAT_EVENTS = frozenset({"task_started", "task_finished", "spend", "heartbeat_poll", "smoke"})

EXIT_HEALTHY = 0
EXIT_ROLLED_BACK = 1
EXIT_CANNOT_VERIFY = 2

DEFAULT_RESOURCE_GROUP = "rg-agent-crew"
DEFAULT_APP = "ca-agent-crew"
DEFAULT_JOB = "ca-agent-crew-smoke"
DEFAULT_WATCH_SECONDS = 600  # 10 minutes: the smoke Job should finish in one or two
DEFAULT_POLL_SECONDS = 30
# Transient Azure Table reads failed the watch on three straight
# deploys (#237: 4s read timeout; #239/#233: empty response failing
# json.loads), each time after the smoke Job had already succeeded.
# Retry the ledger read this many times before calling the deploy
# unverifiable. The retry interval reuses poll_seconds: at most two
# extra 30s waits, inside the watch window.
LEDGER_READ_ATTEMPTS = 3


def parse_ts(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp to an aware datetime; None if unparseable."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def has_heartbeat(entries: list[dict], since: datetime, revision: str | None = None) -> bool:
    """True if a fresh heartbeat exists, pinning watch events to the revision."""
    for entry in entries:
        if entry.get("event") not in HEARTBEAT_EVENTS:
            continue
        if entry["event"] == "heartbeat_poll" and revision is not None and entry.get("revision") != revision:
            continue
        ts = parse_ts(entry.get("ts"))
        if ts is not None and ts >= since:
            return True
    return False


def _run(cmd: list[str]) -> str:
    """Run a command (no shell), return stdout, raise on failure."""
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(
            f"command failed ({proc.returncode}): {' '.join(cmd)}\n{proc.stderr.strip()}"
        )
    return proc.stdout


def revision_created_time(runner, resource_group: str, app: str, revision: str) -> datetime:
    """Creation time of a revision, from `az containerapp revision show`."""
    out = runner(
        [
            "az", "containerapp", "revision", "show",
            "-g", resource_group, "-n", app, "--revision", revision,
            "--query", "properties.createdTime", "-o", "tsv",
        ]
    ).strip()
    created = parse_ts(out)
    if created is None:
        raise RuntimeError(f"could not parse revision createdTime: {out!r}")
    return created


def revision_table_url(runner, resource_group: str, app: str, revision: str) -> str:
    """Read the ledger backend from the exact revision, not the app template."""
    out = runner(
        [
            "az", "containerapp", "revision", "show",
            "-g", resource_group, "-n", app, "--revision", revision,
            "--query",
            "properties.template.containers[0].{image:image,url:env[?name=='CREW_LEDGER_TABLE_URL'].value | [0]}",
            "-o", "json",
        ]
    )
    container = json.loads(out)
    if not container or "containerapps-helloworld" in container.get("image", ""):
        return ""
    return container.get("url") or ""


def open_table(url):
    from crew.ledger import TableError, TableLedger

    try:
        return TableLedger(url)
    except TableError as exc:
        raise RuntimeError(str(exc)) from exc


def start_smoke_job(runner, resource_group: str, job: str) -> str:
    """Start one smoke Job execution; return its ARM execution name."""
    out = runner(
        ["az", "containerapp", "job", "start",
         "-g", resource_group, "-n", job, "-o", "json"]
    )
    execution = json.loads(out).get("name") if out.strip() else None
    if not isinstance(execution, str) or not execution:
        raise RuntimeError(f"smoke Job start returned no execution name: {out!r}")
    return execution


def job_execution_status(runner, resource_group: str, job: str, execution: str) -> str:
    """Status of one Job execution: Running, Succeeded, Failed."""
    out = runner(
        ["az", "containerapp", "job", "execution", "show",
         "-g", resource_group, "-n", job,
         "--job-execution-name", execution,
         "--query", "properties.status", "-o", "tsv"]
    ).strip()
    if not out:
        raise RuntimeError(f"no status for Job execution {execution}")
    return out


def rollback(runner, resource_group: str, app: str, previous: str, new: str) -> None:
    """Reactivate the last good revision, then deactivate the new one."""
    runner(
        ["az", "containerapp", "revision", "activate",
         "-g", resource_group, "-n", app, "--revision", previous]
    )
    runner(
        ["az", "containerapp", "revision", "deactivate",
         "-g", resource_group, "-n", app, "--revision", new]
    )


def _read_ledger_with_retry(table_factory, url, sleep, poll_seconds,
                            attempts=LEDGER_READ_ATTEMPTS):
    """Read the ledger, retrying transient failures; None if all fail.

    Each attempt opens a fresh ledger: a TableLedger that failed a
    read keeps the failure and refuses the next read, so only a new
    instance actually retries. A systematic failure (no Table Data
    Reader, bad URL) fails every attempt the same way and still
    ends unverifiable, just 60s later.
    """
    last_error = None
    for attempt in range(attempts):
        try:
            return table_factory(url).entries()
        except Exception as exc:
            last_error = exc
            print(
                f"ledger read failed (attempt {attempt + 1}/{attempts}): {exc}",
                file=sys.stderr,
            )
            if attempt + 1 < attempts:
                sleep(poll_seconds)
    print(f"cannot verify new revision: {last_error}", file=sys.stderr)
    return None


def watch(
    resource_group: str,
    app: str,
    new_revision: str,
    previous_revision: str,
    watch_seconds: int = DEFAULT_WATCH_SECONDS,
    poll_seconds: int = DEFAULT_POLL_SECONDS,
    runner=_run,
    sleep=time.sleep,
    now=lambda: datetime.now(timezone.utc),
    job: str = DEFAULT_JOB,
    table_factory=open_table,
) -> int:
    """Start the smoke Job; roll back unless it succeeds and writes a smoke event.

    Returns an exit code: 0 healthy, 1 rolled back, 2 cannot verify.
    A Job that succeeds but writes no smoke event is unverifiable,
    not healthy — the event is the proof, and a missing one means
    the write path (or the read) is broken.
    """
    if not previous_revision or previous_revision == new_revision:
        print(
            "cannot roll back: no usable previous revision "
            f"(previous={previous_revision!r}, new={new_revision!r})",
            file=sys.stderr,
        )
        return EXIT_CANNOT_VERIFY
    try:
        since = revision_created_time(runner, resource_group, app, new_revision)
        url = revision_table_url(runner, resource_group, app, new_revision)
        if not url:
            raise RuntimeError("new revision does not have a Table ledger")
        # Startup probe: constructing the ledger reads one row, so a
        # ledger that cannot be read at all fails here, before the
        # smoke Job starts. `table` itself is not read again; the
        # post-smoke read opens a fresh ledger per retry attempt.
        table = table_factory(url)
        execution = start_smoke_job(runner, resource_group, job)
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as exc:
        print(f"cannot verify new revision: {exc}", file=sys.stderr)
        return EXIT_CANNOT_VERIFY

    print(f"smoke Job execution {execution} started for revision {new_revision}.")
    deadline = now() + timedelta(seconds=watch_seconds)
    verdict = "smoke-timed-out"
    while True:
        try:
            status = job_execution_status(runner, resource_group, job, execution)
        except Exception as exc:
            print(f"cannot verify new revision: {exc}", file=sys.stderr)
            return EXIT_CANNOT_VERIFY
        if status == "Succeeded":
            entries = _read_ledger_with_retry(
                table_factory, url, sleep, poll_seconds
            )
            if entries is None:
                return EXIT_CANNOT_VERIFY
            if has_heartbeat(entries, since):
                print(
                    f"revision {new_revision} is healthy "
                    f"(smoke Job {execution} succeeded and wrote a smoke event)."
                )
                return EXIT_HEALTHY
            print(
                f"smoke Job {execution} succeeded but wrote no smoke event; "
                "cannot verify",
                file=sys.stderr,
            )
            return EXIT_CANNOT_VERIFY
        if status in {"Failed", "Cancelled"}:
            verdict = "smoke-failed"
            break
        if now() >= deadline:
            break
        sleep(poll_seconds)

    try:
        if revision_table_url(runner, resource_group, app, previous_revision) != url:
            raise RuntimeError("previous revision does not use the same Table ledger")
    except (RuntimeError, ValueError, subprocess.SubprocessError, OSError) as exc:
        print(f"revision {new_revision} is unhealthy ({verdict}); no rollback: {exc}", file=sys.stderr)
        return EXIT_CANNOT_VERIFY

    print(f"revision {new_revision} is unhealthy: {verdict}. Rolling back to {previous_revision}.")
    try:
        rollback(runner, resource_group, app, previous_revision, new_revision)
    except RuntimeError as exc:
        print(f"rollback failed: {exc}", file=sys.stderr)
        return EXIT_ROLLED_BACK
    print(f"rolled back to {previous_revision}; new revision {new_revision} deactivated.")
    return EXIT_ROLLED_BACK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--resource-group", default=DEFAULT_RESOURCE_GROUP)
    parser.add_argument("--app", default=DEFAULT_APP)
    parser.add_argument("--job", default=DEFAULT_JOB)
    parser.add_argument("--new-revision", required=True)
    parser.add_argument("--previous-revision", required=True)
    parser.add_argument("--watch-seconds", type=int, default=DEFAULT_WATCH_SECONDS)
    parser.add_argument("--poll-seconds", type=int, default=DEFAULT_POLL_SECONDS)
    args = parser.parse_args(argv)
    return watch(
        args.resource_group,
        args.app,
        args.new_revision,
        args.previous_revision,
        watch_seconds=args.watch_seconds,
        poll_seconds=args.poll_seconds,
        job=args.job,
    )


if __name__ == "__main__":
    raise SystemExit(main())
