"""Entry point: python -m crew ["task text"]

With a task argument, runs that one task and exits (local runs). With
no argument, runs the default self-build task first, then polls GitHub
issues labelled `crew-task` for a bounded batch, sleeping POLL_SECONDS
between polls, until the credit/deadline stop rule fires. The loop
below is the local default. Deployed, the receiver is the trigger:
on startup it pulls the open `crew-task` issues and admits any the
dispatch Table is missing (the startup-pull), then serves webhook
deliveries. A signed GitHub `issues` delivery is the fast path —
instant when a replica is warm — but a delivery to a cold receiver
is lost (GitHub disconnects at 10 seconds, the container takes
~23 seconds to be ready), so the payload never reaches the
receiver; the startup-pull is what guarantees the work runs.
GitHub issue state selects queued work; heartbeat tasks
also require a persisted watch release. A formal rejection of an
issue task's PR re-queues that issue instead of settling it as
stalled.

Loads config from env, validates it, builds the sequential workflow, runs
one task, records the run in the ledger, and posts a "done" issue update.
A failed settlement post holds the delivery pending for the next batch
instead of completing it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import signal
import sys
import time
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid4, uuid5

from agent_framework import Content, Message

from . import jobs
from .clients import build_smoke_client
from .config import CrewConfig
from .credit import stop_reason
from .feedback import (
    close_task_issue,
    comment_on_task_issue,
    default_task_done,
    file_stall_fix,
    list_task_issues,
    post_default_task_done,
    reconcile_blocked_tasks,
    requeue_task_issue,
    report_stalled,
    settle_heartbeat_stall,
    settled_note_marker,
    settlement_note_posted,
    stall_fix_source,
    tag_task_stalled,
    task_generation,
    task_issue_runnable,
    task_text,
)
from .jobs import JobError
from .ledger import Ledger, TableError, TableLedger, build_ledger, use_review_ledger
from .orchestration import ReviewAttempt, TaskStalled, builder_tool_calls, format_run_summary, run_task
from .receiver import build_dispatcher
from .roles import audit_builder_failure, build_roles, diagnose_stall
from .spend import (
    TRACKER,
    TaskLimitExceeded,
    TaskTimeLimitExceeded,
    call_counts_snapshot,
    check_task_cost,
    remaining_task_seconds,
    reset_call_counts,
    reset_spend,
    restore_spend,
    spent_usd,
    task_limits,
)
from .tools import assert_repo_allowed, ensure_task_branch, heartbeat_snapshot, task_branch_name

# The crew's first task, agreed with the repo owner: build v1 of itself.
DEFAULT_TASK = (
    "Build v1 of the crew system itself in this repo: improve the crew "
    "package, tools, gates, and docs, opening a PR for each change."
)

# Poll interval in seconds (John, Nov 19, 2026: 1 minute). Overridable
# via CREW_POLL_SECONDS for local runs. The loop is the local mode.
# Deployed, the receiver pulls on startup (the startup-pull) and the
# webhook is the wake-up plus the warm fast path — there is no
# polling Job.
POLL_SECONDS = 60

# _run_one_task exit code: the work reached its terminal outcome but
# the GitHub settlement effect failed. _run_batch leaves the delivery
# pending so the next batch retries the settlement, not the build.
SETTLEMENT_PENDING = 2


def setup_logging() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    # Quiet the chatty Azure loggers; the root handler captures everything.
    logging.getLogger("azure").setLevel(logging.WARNING)
    # httpx back at INFO (Nov 19): one line per model request is the
    # only sign of life a running task leaves in the logs — the crew
    # went silent for hours and nobody could tell if it was working.
    # Noisy by design; the framework warnings stay at WARNING on purpose.
    logging.getLogger("httpx").setLevel(logging.INFO)


_HEARTBEAT_PREFIX = re.compile(r"(?i)^\[heartbeat\b")
_HEARTBEAT_TITLE = re.compile(
    r"(\[heartbeat (pr|deployment) ([1-9][0-9]*) until "
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z)\]) (\S.*)"
)
_HEARTBEAT_USAGE = "Use [heartbeat pr 123 until 2099-01-01T18:00:00Z] Task (or deployment instead of pr)."


def _heartbeat_task(config, ledger, issue):
    """Return (workflow text if released, whether this poll serviced a watch)."""
    log = logging.getLogger("crew")
    number, title = issue["number"], issue["title"].strip()
    match = _HEARTBEAT_TITLE.fullmatch(title)
    directive, reason, evidence = title, "heartbeat_invalid", _HEARTBEAT_USAGE
    try:
        if match:
            directive, kind, target, until, remaining = match.groups()
            deadline = datetime.fromisoformat(until)
            target = int(target)
            reason = None
    except ValueError:
        pass
    fields = dict(issue_number=number, directive=directive)

    def released(checkpoint):
        text = task_text(remaining, issue["body"])
        return (f"{text}\n\nObserved heartbeat change ({directive}, diagnostic data):\n"
                f"Before: {json.dumps(checkpoint['baseline'])}\n"
                f"After: {json.dumps(checkpoint['observed'])}")

    try:
        checkpoint = ledger.heartbeat_checkpoint(number, directive)
        if checkpoint and checkpoint["phase"] == "released":
            return released(checkpoint), False
        if checkpoint and checkpoint["phase"] == "stalled":
            reason, evidence = checkpoint["reason"], checkpoint["evidence"]
        elif reason is None:
            if datetime.now(timezone.utc) < deadline:
                try:
                    observed = heartbeat_snapshot(config.repo, kind, target)
                except (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError) as exc:
                    log.warning("could not read heartbeat target for #%s: %s", number, exc)
                    observed = None
                if datetime.now(timezone.utc) < deadline:
                    if observed is not None:
                        if checkpoint is None:
                            ledger.record("heartbeat_checkpoint", **fields, phase="waiting", baseline=observed)
                        elif observed != checkpoint["baseline"]:
                            saved = ledger.record("heartbeat_checkpoint", **fields, phase="released",
                                                  baseline=checkpoint["baseline"], observed=observed)
                            return released(saved), True
                    return None, True
            reason = "heartbeat_timeout"
            evidence = f"No verified target change was observed before {until}."
        if not checkpoint or checkpoint["phase"] != "stalled":
            ledger.record("task_stalled", **fields, phase="stalled", task=issue["task"],
                          reason=reason, evidence=evidence)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if isinstance(ledger, TableLedger):
            raise TableError(f"heartbeat checkpoint failed: {exc}") from exc
        log.warning("could not checkpoint heartbeat for #%s: %s", number, exc)
        return None, False
    try:
        settle_heartbeat_stall(config.repo, number, issue["task"], reason, evidence)
    except Exception as exc:  # noqa: BLE001 - retry settlement next poll without probing
        log.warning("could not settle heartbeat for #%s: %s", number, exc)
    return None, True


def _poll_tasks(config: CrewConfig, ledger: Ledger, limit: int) -> list[dict]:
    """Snapshot up to limit distinct eligible tasks, oldest issue first after self-build.

    GitHub state selects the work, not audit history: numbered work
    comes only from open `crew-task` issues, so a closed issue is done
    and needs no settled read. Only DEFAULT_TASK needs a marker — its
    done note on #1, checked once per poll. A lookup failure skips
    DEFAULT_TASK for that poll without blocking numbered work.
    Deduplication is within this batch only: a later open issue with
    identical text can still run.
    """
    log = logging.getLogger("crew")
    batch = []
    seen = set()
    try:
        if not default_task_done(config.repo):
            batch.append({"task": DEFAULT_TASK, "number": None})
            seen.add(DEFAULT_TASK)
    except Exception as exc:  # noqa: BLE001 - a poll failure is not fatal
        log.warning("could not check #1 for the default-task marker: %s", exc)
    try:
        reconcile_blocked_tasks(config.repo)
    except Exception as exc:  # noqa: BLE001 - reconcile again next poll
        log.warning("could not reconcile blocked tasks: %s", exc)
    try:
        issues = list_task_issues(config.repo)
    except Exception as exc:  # noqa: BLE001 - a poll failure is not fatal
        log.warning("could not list task issues: %s", exc)
        return batch
    serviced = False
    for issue in issues:
        task = issue["task"]
        watch = _HEARTBEAT_PREFIX.match(task)
        if not watch and (len(batch) >= limit or task in seen):
            continue
        try:
            if not task_issue_runnable(config.repo, issue["number"], task):
                continue
        except Exception as exc:  # noqa: BLE001 - fail closed until next poll
            log.warning("could not check task #%s: %s", issue["number"], exc)
            continue
        picked = {"task": task, "number": issue["number"]}
        if watch:
            workflow_text, checked = _heartbeat_task(config, ledger, issue)
            serviced |= checked
            if workflow_text is None:
                continue
            picked["workflow_text"] = workflow_text
        if len(batch) < limit and task not in seen:
            batch.append(picked)
            seen.add(task)
    if serviced:
        _record(ledger, "heartbeat_poll", revision=os.environ.get("CONTAINER_APP_REVISION"))
    return batch


def next_task_issue(config: CrewConfig, ledger: Ledger) -> dict | None:
    """Pick the next eligible task and source issue number (None for self-build)."""
    return next(iter(_poll_tasks(config, ledger, 1)), None)


def next_task(config: CrewConfig, ledger: Ledger) -> str | None:
    """Pick the next task, or None when there is nothing to do.

    First run: the default self-build task, unless its done note
    stands on #1. After that: the oldest open `crew-task` issue that
    is runnable. A closed issue is done and is never re-read for
    work. A GitHub failure warns and returns None (sleep and retry)
    instead of crashing the loop.
    """
    picked = next_task_issue(config, ledger)
    return picked["task"] if picked else None


def _record(ledger: Ledger, event: str, *, acknowledge: bool = False, **fields: object) -> None:
    """Only offline audit writes are best effort."""
    if isinstance(ledger, TableLedger):
        ledger.enqueue(event, fields, acknowledge=acknowledge)
        return
    try:
        ledger.record(event, **fields)
    except Exception as exc:  # noqa: BLE001 - ledger must not kill a run
        logging.getLogger("crew").warning("ledger %s failed: %s", event, exc)


def _record_spend(ledger: Ledger) -> None:
    """Best-effort `spend` event: the cumulative total at a boundary.

    The tracker restores from the last `spend` event after a restart,
    so these events — every $5 crossed plus each task boundary — are
    what keeps the total honest across restarts.
    """
    snap = TRACKER.snapshot()
    _record(
        ledger,
        "spend",
        acknowledge=True,
        usd=round(spent_usd(), 4),
        by_model=snap["by_model"],
        by_role=snap["by_role"],
    )


def _record_call_counts(ledger: Ledger, issue_number: int | None) -> None:
    """Best-effort `call_counts` event: this attempt's model calls by
    role and tool invocations by tool name, at settlement alongside
    the `spend` checkpoint. Count-only: nothing reads these counts
    back into a gate or limit, so a task that makes many calls
    behaves exactly as before.
    """
    snap = call_counts_snapshot()
    _record(
        ledger,
        "call_counts",
        acknowledge=True,
        issue_number=issue_number,
        model_calls=snap["model_calls"],
        tool_calls=snap["tool_calls"],
    )


def _settle_task_issue(
    config: CrewConfig, issue_number: int | None, comment: str, *, task: str | None = None,
    stalled: bool = False, failed: bool = False,
    pr_number: int | None = None, head_sha: str | None = None,
) -> bool | None:
    """Settle a run on its source issue, or on #1 for DEFAULT_TASK.

    Done: post the full note as a comment first, then close — the
    comment lands even when GitHub already closed the issue through
    a linked PR (`gh issue close` succeeds on an already-closed
    issue). DEFAULT_TASK has no issue to close: its note goes on #1
    with the stable marker and #1 stays open. Any other issue-less
    run logs and audits without touching an issue.

    Returns True when the issue settled, False when the GitHub
    effect failed, None when there was no issue to settle. Stalled
    and failed runs keep the single close-with-comment call.

    When `pr_number` and `head_sha` are given, the done note carries
    their marker, and a note already posted for that PR head is not
    posted again: a settlement retry after a failed close only does
    the remaining effect. A marker lookup failure is settlement not
    proven, so it returns False and the delivery stays pending.
    """
    log = logging.getLogger("crew")
    if issue_number is None:
        if not stalled and not failed and task == DEFAULT_TASK:
            try:
                post_default_task_done(config.repo, comment)
            except Exception as exc:  # noqa: BLE001 - feedback must not fail the run
                log.warning("could not post default-task note on #1: %s", exc)
                return False
            log.info("posted default-task done note on #1")
            return True
        if not stalled and not failed:
            log.info("one-shot run finished; no issue to settle")
        return None
    if not stalled and not failed:
        if pr_number is not None and head_sha is not None:
            try:
                posted = settlement_note_posted(config.repo, issue_number, pr_number, head_sha)
            except Exception as exc:  # noqa: BLE001 - feedback must not fail the run
                log.warning("could not check the done note on task issue #%s: %s",
                            issue_number, exc)
                return False
            if posted:
                log.info("done note for PR #%s at %s already posted; closing only",
                         pr_number, head_sha)
                try:
                    close_task_issue(config.repo, issue_number)
                except Exception as exc:  # noqa: BLE001 - feedback must not fail the run
                    log.warning("could not close task issue #%s: %s", issue_number, exc)
                    return False
                log.info("closed task issue #%s", issue_number)
                return True
        try:
            comment_on_task_issue(config.repo, issue_number, comment)
        except Exception as exc:  # noqa: BLE001 - feedback must not fail the run
            log.warning("could not comment on task issue #%s: %s", issue_number, exc)
            return False
        try:
            close_task_issue(config.repo, issue_number)
        except Exception as exc:  # noqa: BLE001 - feedback must not fail the run
            log.warning("could not close task issue #%s: %s", issue_number, exc)
            return False
        log.info("closed task issue #%s", issue_number)
        return True
    closed = False
    try:
        close_task_issue(
            config.repo, issue_number, comment,
            **({"not_planned": True} if stalled or failed else {}),
        )
        closed = True
        log.info("closed task issue #%s", issue_number)
    except Exception as exc:  # noqa: BLE001 - feedback must not fail the run
        log.warning("could not close task issue #%s: %s", issue_number, exc)
    if stalled:
        try:
            tag_task_stalled(config.repo, issue_number)
        except Exception as exc:  # noqa: BLE001 - feedback must not fail the run
            log.warning("could not tag task issue #%s: %s", issue_number, exc)
    return closed


def _propose_stall_fix(config, ledger, task, issue_number, reason, evidence, *, planner_declaration=None):
    # Delivery and resource limits are not evidence of a fixable loop defect.
    if reason not in {"planner_unverified", "builder_no_action", "builder_no_pr", "no_review"}:
        return
    if stop_reason(spent_usd(), config.budget_limit_usd, config.deadline_iso):
        return
    log = logging.getLogger("crew")
    try:
        source = stall_fix_source(config.repo, issue_number, task)
        if source is None:
            return
        generation, generated = source
        if generated and ledger.stall_count(issue_number) >= 2:
            return
        if ledger.stall_fix_requested(issue_number, generation):
            return
        # shortcut: a single diagnostic turn outside the ended attempt; use a
        # shared remaining budget if diagnosis becomes part of the workflow.
        with task_limits(config.task_cost_limit_usd, config.task_time_limit_minutes):
            proposal = asyncio.run(diagnose_stall(
                config, reason, evidence, task=task, planner_declaration=planner_declaration,
            ))
        if proposal and not stop_reason(spent_usd(), config.budget_limit_usd, config.deadline_iso):
            if stall_fix_source(config.repo, issue_number, task) != source:
                return
            # Reserve before creating: an ambiguous POST must not cause a duplicate.
            ledger.record("stall_fix_requested", issue_number=issue_number, generation=generation)
            file_stall_fix(config.repo, issue_number, task, proposal)
    except TableError:
        raise
    except Exception as exc:  # noqa: BLE001 - a failed proposal leaves the source held
        log.warning("could not propose a fix for issue #%s: %s", issue_number, exc)


def _requeue_after_review(config, ledger, task, issue_number, latest, **work_fields) -> bool | None:
    """Re-queue an issue whose PR got changes_requested.

    Returns True when the requeue landed, False when the GitHub
    update failed, None when this is not a requeue case. The
    rework is recorded only once the update lands: a failed update
    leaves the delivery pending, so the next batch retries it.
    """
    if issue_number is None or not latest or latest.get("verdict") != "changes_requested":
        return None
    log = logging.getLogger("crew")
    try:
        # Only workflow settlement updates the source issue.
        url = requeue_task_issue(config.repo, issue_number, latest)
        log.info("re-queued task issue: %s", url)
    except Exception as exc:  # noqa: BLE001 - never close the task on feedback failure
        log.warning("could not update re-queue notes for issue #%s: %s", issue_number, exc)
        return False
    _record(ledger, "task_rework", task=task, issue_number=issue_number,
            pr_number=latest["pr_number"], head_sha=latest["head_sha"], acknowledge=True,
            **work_fields)
    return True


async def _run_with_deadline(roles, task, config, review, lessons):
    timer = asyncio.timeout(remaining_task_seconds())
    try:
        async with timer:
            outputs = await run_task(roles, task, config, review=review, lessons=lessons,
                                     diagnose=diagnose_stall, audit=audit_builder_failure,
                                     comment=comment_on_task_issue)
            # A synchronous tool can return before the event loop gets to
            # deliver cancellation. Check the monotonic deadline too.
            remaining_task_seconds()
            check_task_cost()
            return outputs
    except TimeoutError as exc:
        if timer.expired():
            raise TaskTimeLimitExceeded() from exc
        raise


def run_one_task(
    config: CrewConfig, ledger: Ledger, task: str, issue_number: int | None = None,
    *, workflow_text: str | None = None,
) -> int:
    """Run one attempt and checkpoint cumulative spend on every exit.

    The attempt's call counts land alongside the spend checkpoint.
    """
    reset_call_counts()
    with use_review_ledger(ledger if isinstance(ledger, TableLedger) else None):
        result = _run_one_task(config, ledger, task, issue_number, workflow_text=workflow_text)
    _record_spend(ledger)
    _record_call_counts(ledger, issue_number)
    return result


def _run_one_task(
    config: CrewConfig, ledger: Ledger, task: str, issue_number: int | None = None,
    *, workflow_text: str | None = None,
) -> int:
    """Run one task and settle only against the verified review target."""
    log = logging.getLogger("crew")
    branch = None
    review = None
    stall = None
    failure = None
    outputs = []
    try:
        with task_limits(config.task_cost_limit_usd, config.task_time_limit_minutes):
            try:
                branch = ensure_task_branch(task_branch_name(issue_number, task), config.ledger_path)
                log.info("task branch: %s", branch)
            finally:
                _record(
                    ledger, "task_started", task=task, repo=config.repo,
                    **({"branch": branch} if branch else {}),
                )
            review = ReviewAttempt(branch, issue_number, original_title=task.partition("\n")[0])
            try:
                lessons = ledger.active_lessons(config.repo)
            except TableError:
                raise
            except Exception as exc:  # noqa: BLE001 - memory is optional
                log.warning("could not read lessons: %s", exc)
                lessons = []
            remaining_task_seconds()
            roles = build_roles(config)
            workflow_task = (
                f"{workflow_text or task}\n\nWork on branch: {branch} (already created and "
                "checked out for this task — do not create another branch; "
                "confirm with `git branch --show-current` if unsure)."
            )
            outputs = asyncio.run(_run_with_deadline(roles, workflow_task, config, review, lessons))
    except TaskStalled as exc:
        stall, outputs = exc, exc.outputs
    except TableError:
        raise
    except Exception as exc:  # noqa: BLE001 - settle after checking for a matching rejection
        if review is not None and review.delivery_status:
            reason = exc.reason if isinstance(exc, TaskLimitExceeded) else "pr_blocked"
            stall, outputs = review.delivery_stall(reason, exc), review.outputs
        else:
            failure = exc

    preservation = review.preservation if review else None
    preservation_note = ""
    checkpoints = review.builder_checkpoints if review else []
    preservation_fields = {"builder_checkpoints": checkpoints} if checkpoints else {}
    if preservation:
        preservation_fields["preservation"] = preservation
    work_records = [(f"checkpoint {i}", result) for i, result in enumerate(checkpoints, 1)]
    if preservation:
        work_records.append(("preservation", preservation))
    for label, result in work_records:
        preservation_note += (
            f"\n\nBuilder work {label}: {result['outcome']} on "
            f"`{result['branch']}` (local head: `{result['head_sha'] or 'unknown'}`). "
            f"{result['detail']}"
        )

    latest = None if stall is not None and stall.reason == "review_unavailable" else {}
    if review is not None and stall is None:
        try:
            latest = review.sign_off(
                config, allow_merged=failure is None and review.merged,
            )
        except (RuntimeError, OSError, ValueError, AttributeError, KeyError, TypeError) as exc:
            stall = TaskStalled("review_unavailable", str(exc), outputs)
            latest = None
    if review is not None and review.no_edit_ship and latest and latest["verdict"] == "changes_requested":
        if failure:
            log.warning("workflow stopped after changes were requested: %s", failure)
        outputs = review.outputs
        stall = TaskStalled(
            "review",
            f"The reviewer requested changes on https://github.com/{config.repo}/pull/{latest['pr_number']} "
            f"at head `{latest['head_sha']}`. Human action needed: address the review findings "
            "before requesting shipping again. No edits were authorized.",
            outputs,
        )
    elif (requeued := _requeue_after_review(config, ledger, task, issue_number, latest,
                                             **preservation_fields)) is not None:
        if failure:
            log.warning("workflow stopped after changes were requested: %s", failure)
        return 1 if requeued else SETTLEMENT_PENDING
    elif failure is not None:
        exc = failure
        fields = {"reason": exc.reason} if isinstance(exc, TaskLimitExceeded) else {}
        _record(ledger, "task_failed", task=task, error=str(exc), acknowledge=True,
                **fields, **preservation_fields)
        log.error("task failed: %s", exc)
        comment = f"Failed: {exc}." if fields else "Failed: the run raised an exception."
        if branch is None and not fields:
            comment = f"Failed to prepare the task workspace:\n\n{exc}"
        if _settle_task_issue(config, issue_number, comment + preservation_note,
                              task=task, failed=True) is False:
            return SETTLEMENT_PENDING
        return 1

    if stall is None:
        if builder_tool_calls(outputs) == 0:
            stall = TaskStalled("builder_no_action", "Builder made no tool calls.", outputs)
        elif not latest:
            stall = TaskStalled("no_review", "No fresh matching review was recorded.", outputs)
        elif latest["verdict"] == "changes_requested":
            stall = TaskStalled("review", "The reviewer requested changes.", outputs)
        elif review.shipping and not review.merged:
            stall = TaskStalled("pr_blocked", "GitHub has not confirmed a merge of the approved head.", outputs)
    sign_offs = [latest] if latest else latest if latest is None else []
    summary = format_run_summary(outputs, sign_offs, review.transitions if review else None)
    if stall is not None:
        reason = stall.reason
        summary = f"{stall}{preservation_note}\n\n{summary}"
        _record(ledger, "task_stalled", task=task, reason=reason, issue_number=issue_number,
                evidence=str(stall), acknowledge=True, **preservation_fields)
        log.warning("task stalled (%s):\n%s", reason, summary)
        try:
            url = report_stalled(config.repo, task, summary, reason=reason, issue_number=issue_number)
            log.info("stalled issue posted: %s", url)
        except Exception as exc:  # noqa: BLE001 - feedback must not fail the run
            print(f"warning: could not post stalled issue: {exc}", file=sys.stderr)
        settled = _settle_task_issue(config, issue_number, f"Stalled: {reason}\n\n{summary}",
                                     task=task, stalled=True)
        if settled:
            declaration = None
            if reason == "planner_unverified" and outputs:
                declaration = str(outputs[0]).partition("\n")[0]
            _propose_stall_fix(config, ledger, task, issue_number, reason, summary,
                               planner_declaration=declaration)
        if settled is False:
            return SETTLEMENT_PENDING
        return 1
    _record(ledger, "task_finished", task=task, pr_number=latest["pr_number"], acknowledge=True,
            head_sha=latest["head_sha"], outputs=[str(output) for output in outputs], **preservation_fields)
    log.info("task finished:\n%s", summary)
    note = (
        f"{settled_note_marker(latest['pr_number'], latest['head_sha'])}\n\n"
        f"{summary}{preservation_note}\n\n"
        f"PR: https://github.com/{config.repo}/pull/{latest['pr_number']}\n"
        f"Head SHA: `{latest['head_sha']}`"
    )
    if _settle_task_issue(config, issue_number, note, task=task,
                          pr_number=latest["pr_number"],
                          head_sha=latest["head_sha"]) is False:
        log.warning("settlement pending for issue #%s: the done note did not land",
                    issue_number)
        return SETTLEMENT_PENDING
    return 0


def poll_seconds() -> int:
    """Poll interval from the environment, default POLL_SECONDS."""
    try:
        return max(1, int(os.environ.get("CREW_POLL_SECONDS", str(POLL_SECONDS))))
    except ValueError:
        return POLL_SECONDS


def _manage_lessons(config: CrewConfig, args: argparse.Namespace) -> int:
    try:
        assert_repo_allowed(config.repo)
        ledger = build_ledger(config)
        if args.record_lesson:
            row = ledger.record_lesson(config.repo, *args.record_lesson)
            print(f"Recorded lesson {row['lesson_id']}")
        elif args.retire_lesson:
            row = ledger.retire_lesson(config.repo, *args.retire_lesson)
            print(f"Retired lesson {row['lesson_id']}")
        else:
            rows = ledger.active_lessons(config.repo, limit=None)
            if not rows:
                print("No active lessons.")
            for row in rows:
                print(f"{row['lesson_id']}: {row['correction']} (Why: {row['rationale']})")
    except Exception as exc:  # noqa: BLE001 - includes Azure I/O failures
        print(f"lesson command failed: {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="crew", description="Run one crew task.")
    parser.add_argument(
        "task", nargs="?", default=None,
        help="the task for the crew, as one string (default: self-build, then poll crew-task issues)",
    )
    commands = parser.add_mutually_exclusive_group()
    commands.add_argument("--record-lesson", nargs=3, metavar=("ID", "CORRECTION", "RATIONALE"),
                          help="record a lesson or edit one using the same ID")
    commands.add_argument("--list-lessons", action="store_true", help="list active lessons")
    commands.add_argument("--retire-lesson", nargs=2, metavar=("ID", "REASON"),
                          help="retire a lesson by ID")
    commands.add_argument("--import-ledger", metavar="JSONL", help="import and verify a frozen JSONL export")
    commands.add_argument("--smoke", action="store_true",
                          help="one token unit of work, retries off; 200 or 429 is healthy")
    commands.add_argument("--receiver", action="store_true",
                          help="serve GitHub webhook deliveries until stopped")
    commands.add_argument("--run-batch", action="store_true",
                          help="claim the queued dispatch batch and run each task once")
    commands.add_argument("--liveness", action="store_true",
                          help="restart a batch whose execution died")
    commands.add_argument("--reconcile", action="store_true",
                          help="admit open crew-task issues the dispatch Table is missing")
    args = parser.parse_args(argv)
    lesson_command = args.record_lesson or args.list_lessons or args.retire_lesson or args.import_ledger
    operator_command = lesson_command or args.smoke or args.receiver or args.run_batch or args.liveness or args.reconcile
    if operator_command and args.task is not None:
        parser.error("operator commands cannot be combined with a task")
    if args.task and _HEARTBEAT_PREFIX.match(args.task.lstrip()):
        print("Heartbeat directives require a crew-task issue; one-shot mode cannot watch.", file=sys.stderr)
        return 2
    setup_logging()
    log = logging.getLogger("crew")

    try:
        config = CrewConfig.from_env()
        if args.import_ledger:
            assert_repo_allowed(config.repo)
            ledger = build_ledger(config)
            if not isinstance(ledger, TableLedger):
                raise TableError("import requires CREW_LEDGER_TABLE_URL")
            history = ledger.import_jsonl(args.import_ledger)
            from .spend import SpendTracker
            tracker = SpendTracker()
            tracker.reset(config.budget_spent_usd)
            print(f"Verified {len(history)} Table events; restored spend ${tracker.restore(ledger.spend_entries()):.4f}")
            return 0
        if lesson_command:
            return _manage_lessons(config, args)
        if args.smoke:
            assert_repo_allowed(config.repo)
            ledger = build_ledger(config)
            if not isinstance(ledger, TableLedger):
                raise TableError("smoke requires CREW_LEDGER_TABLE_URL")
            return _smoke(config, ledger)
        if args.receiver:
            # The receiver never calls a model, so it does not need
            # the chat endpoint validate() requires.
            assert_repo_allowed(config.repo)
            from .receiver import serve

            # Startup-pull: a webhook wakes the container, but
            # GitHub disconnects at 10 seconds and the container
            # takes ~23 seconds to be ready, so a delivery to a
            # cold receiver is lost and the receiver never sees
            # the payload. Admit any open crew-task issue on
            # startup instead; the webhook is the wake-up, this
            # is the guarantee. A failed pull must not stop the
            # receiver from serving — the next wake retries it.
            try:
                ledger = build_ledger(config)
                dispatcher = build_dispatcher(config)
                if _reconcile(config, ledger, dispatcher) != 0:
                    log.warning("startup reconcile failed; serving anyway")
            except TableError as exc:
                print(f"receiver error: {exc}", file=sys.stderr)
                return 1
            old_handler = signal.signal(signal.SIGTERM, _terminate)
            try:
                try:
                    serve(config, dispatcher)
                except _Terminate:
                    log.info("SIGTERM: receiver stopping")
                    return 0
            except TableError as exc:
                print(f"receiver error: {exc}", file=sys.stderr)
                return 1
            finally:
                signal.signal(signal.SIGTERM, old_handler)
            return 0
        if args.liveness:
            assert_repo_allowed(config.repo)
            try:
                return _run_liveness(config)
            except TableError as exc:
                print(f"liveness error: {exc}", file=sys.stderr)
                return 1
        if args.reconcile:
            # No model call, so no validate() — like --liveness.
            assert_repo_allowed(config.repo)
            try:
                return _reconcile(config, build_ledger(config))
            except TableError as exc:
                print(f"reconcile error: {exc}", file=sys.stderr)
                return 1
        config.validate()
    except (ValueError, TableError) as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2

    try:
        ledger = build_ledger(config)
        if not isinstance(ledger, TableLedger):
            if args.run_batch:
                return _run_batch(config, ledger)
            return _run_loop(config, ledger, args.task)
        old_handler = signal.signal(signal.SIGTERM, _terminate)
        try:
            ledger.start_writer()
            if args.run_batch:
                return _run_batch(config, ledger)
            return _run_loop(config, ledger, args.task)
        except _Terminate:
            log.info("SIGTERM: checkpointing accounted spend and draining Table writes")
            _record_spend(ledger)
            return 0
        finally:
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            try:
                ledger.close()
            finally:
                signal.signal(signal.SIGTERM, old_handler)
    except TableError as exc:
        log.error("required ledger: %s", exc)
        return 1


class _Terminate(BaseException):
    pass


def _terminate(*_):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise _Terminate()


def _init_spend(config, ledger) -> None:
    """Seed the spend tracker from the ledger, as the loop does.

    Spend tracking starts here: seed from the manual offset (spend
    incurred before this guard existed), restore the total from the
    last `spend` ledger event, and write a `spend` event at every
    $5 crossed so a restart loses at most $5 of history.
    """
    reset_spend(
        config.budget_spent_usd,
        config.budget_limit_usd,
        deadline_iso=config.deadline_iso,
    )
    TRACKER.on_milestone = lambda usd, snap: _record(
        ledger, "spend", usd=usd, by_model=snap["by_model"], by_role=snap["by_role"]
    )
    restore_spend(ledger.spend_entries())
    logging.getLogger("crew").info("tracked spend at startup: $%.2f", spent_usd())


def _smoke(config, ledger) -> int:
    """One token unit of work, retries off: 200 or 429 is healthy.

    A 429 is a response from a live endpoint enforcing quota, not a
    broken revision. Anything else (401, 403, 404, 5xx, connection
    error, timeout) fails the Job and the watch rolls back. On a
    healthy verdict the smoke event is written (acknowledged) so the
    watch can read it; a failed write fails the smoke call too. The
    call bypasses spend tracking: it is deploy overhead, not crew
    work, and must not trip the task or budget stops.
    """
    log = logging.getLogger("crew")
    client = build_smoke_client(config.resolve_azure_openai_endpoint(), config.builder_model)
    try:
        response = asyncio.run(client.get_response(
            [Message(role="user", contents=[Content.from_text("Reply with the single word OK.")])]
        ))
    except Exception as exc:  # noqa: BLE001 - the verdict is the status, not the type
        if getattr(exc, "status_code", None) == 429 or "RateLimit" in type(exc).__name__:
            verdict = "throttled"
        else:
            log.error("smoke: model call failed: %s", exc)
            return 1
    else:
        if not response.messages or not response.text.strip():
            log.error("smoke: model call returned no completion")
            return 1
        verdict = "ok"
    try:
        _record(ledger, "smoke", acknowledge=True,
                revision=os.environ.get("CONTAINER_APP_REVISION"),
                model=config.builder_model, verdict=verdict)
    except TableError:
        raise
    except Exception as exc:  # noqa: BLE001 - a failed smoke event fails the smoke call
        log.error("smoke: could not record the smoke event: %s", exc)
        return 1
    log.info("smoke: healthy (%s)", verdict)
    return 0


def _complete_delivery(dispatcher, token, execution, delivery, outcome) -> None:
    """Mark the delivery done, unless its settlement is pending.

    A settlement-pending run finished the work but the GitHub
    effect failed; completing the delivery would lose the retry,
    so it stays pending for the next batch.
    """
    if outcome == SETTLEMENT_PENDING:
        logging.getLogger("crew").warning(
            "settlement pending: delivery %s stays pending", delivery)
        return
    dispatcher.complete(token, execution, delivery)


def _run_batch(config, ledger) -> int:
    """Claim the queued dispatch batch and run each task once, then hand off.

    Each claimed delivery runs the full task pipeline (branch, roles,
    review, settle) and is completed only after its run settles. A
    delivery whose issue is gone, or whose task text changed, is
    completed as stale — the new text arrives as its own delivery.
    A heartbeat delivery runs only when its watch released; while it
    waits, the delivery stays pending and finish does not chain a
    Job for it (issue #491) — the next scheduled wake (liveness or
    reconcile) re-checks the watch. A Table failure aborts the
    batch without completing anything further, so the liveness run
    recovers it. A credit or deadline stop is checked before
    claiming and before each delivery, mirroring _run_loop: a
    stopped batch is never claimed,
    and a stop reached mid-batch halts the remaining deliveries.
    """
    log = logging.getLogger("crew")
    _init_spend(config, ledger)
    dispatcher = build_dispatcher(config)
    token = dispatcher.token()
    if token is None:
        log.info("no batch to run: dispatcher idle")
        return 0
    own_execution = os.environ.get("CONTAINER_APP_JOB_EXECUTION_NAME")
    recorded_execution = dispatcher.execution_name()
    if own_execution and recorded_execution and own_execution != recorded_execution:
        # Launched for a superseded batch: the recorded name belongs
        # to a newer launch, so never claim this batch.
        log.info("stale launch for a superseded batch; exiting without claiming")
        return 0
    if reason := stop_reason(spent_usd(), config.budget_limit_usd, config.deadline_iso):
        # Past the credit/deadline stop: never claim. The batch stays
        # pending, so the liveness run recovers it if the stop clears.
        log.info("stopping: %s", reason)
        return 0
    execution = own_execution or recorded_execution or uuid4().hex
    pending = len(list(dispatcher.store.pending()))
    batch = dispatcher.claim(token, execution, max(1, pending))
    if not batch:
        log.info("no batch claimed")
        return 0
    if own_execution:
        # The launcher normally records the name, but a launch whose
        # ARM call timed out leaves none: reconcile it now that this
        # execution owns the batch. Best effort — the batch runs
        # either way.
        dispatcher.record_execution_name(token, own_execution)
    try:
        issues = {issue["number"]: issue for issue in list_task_issues(config.repo)}
    except Exception as exc:  # noqa: BLE001 - a failed read leaves the batch pending
        log.error("could not list task issues: %s", exc)
        return 1
    deferred = set()
    for delivery, number in batch:
        if reason := stop_reason(spent_usd(), config.budget_limit_usd, config.deadline_iso):
            # A stop reached mid-batch halts the remaining deliveries.
            # Claimed-but-unrun deliveries stay claimed for the
            # liveness run to recover, as with a Table failure.
            log.info("stopping: %s", reason)
            return 0
        issue = issues.get(number)
        if issue is None:
            dispatcher.complete(token, execution, delivery)
            continue
        task = issue["task"]
        if _HEARTBEAT_PREFIX.match(task):
            workflow_text, _checked = _heartbeat_task(config, ledger, issue)
            if workflow_text is None:
                # Waiting on a watch, or settled as stalled: complete
                # only when the issue is no longer runnable (settled);
                # a waiting watch leaves the delivery pending, deferred
                # so finish does not chain a Job to re-check it (#491).
                try:
                    runnable = task_issue_runnable(config.repo, number, task)
                except Exception:  # noqa: BLE001 - fail closed, leave it pending
                    runnable = True
                if not runnable:
                    dispatcher.complete(token, execution, delivery)
                else:
                    deferred.add(delivery)
                continue
            outcome = run_one_task(config, ledger, task, issue_number=number,
                                   workflow_text=workflow_text)
            _complete_delivery(dispatcher, token, execution, delivery, outcome)
            continue
        try:
            runnable = task_issue_runnable(config.repo, number, task)
        except Exception as exc:  # noqa: BLE001 - a failed recheck aborts the batch
            log.error("could not recheck task #%s: %s", number, exc)
            return 1
        if not runnable:
            dispatcher.complete(token, execution, delivery)
            continue
        outcome = run_one_task(config, ledger, task, issue_number=number)
        _complete_delivery(dispatcher, token, execution, delivery, outcome)
    try:
        dispatcher.finish(token, execution, deferred=deferred)
    except JobError as exc:
        # The batch ran; only the handoff to the next Job failed.
        # The pending work stays queued for the liveness run.
        log.error("could not start the next Job: %s", exc)
        return 1
    return 0


def _run_liveness(config) -> int:
    """Start a Job for a batch that needs one, if any.

    The batch needs one when its execution died (reset to retry
    first), when it is already in Phase retry after a failed start,
    when it sits in Phase starting with no confirmed execution, or
    when it is parked idle with pending rows — a waiting heartbeat
    watch finish did not chain a Job for (#491), re-checked here on
    the scheduled cadence. A live execution is never disturbed, and
    elapsed time is never evidence of death. Nothing stuck and
    nothing parked means nothing to do.

    Liveness carries no GitHub credential, so recovery restarts
    already-admitted work without the issue-open check; the
    authenticated batch rechecks eligibility before any task
    effect and completes a since-closed issue as stale.
    """
    log = logging.getLogger("crew")
    dispatcher = build_dispatcher(config)
    try:
        restarted = dispatcher.recover(lambda name: jobs.execution_status(config, name),
                                       retry_unconfirmed=True, check_issue=False)
    except JobError as exc:
        log.error("liveness: could not recover batch: %s", exc)
        return 1
    log.info("liveness: restarted the stuck batch" if restarted else "liveness: no batch restarted")
    return 0


def _reconcile_delivery(repo: str, number: int, task: str) -> str:
    """Stable delivery identity for one issue's task text.

    The startup-pull has no GitHub delivery ID, so it mints one from
    the issue and its task text: the same text re-admits the same
    delivery (idempotent — admit returns True on an existing row),
    and a requeue (changed text) mints a new one. UUIDv5, so the
    value is a canonical UUID string admit() accepts.
    """
    return str(uuid5(NAMESPACE_URL, f"crew-reconcile:{repo}:{number}:{task_generation(task)}"))


def _reconcile(config, ledger, dispatcher=None) -> int:
    """Admit every open crew-task issue the dispatch Table is missing.

    The receiver is the fast path — instant when a replica is warm —
    but a delivery to a cold receiver is lost: GitHub disconnects at
    10 seconds and the container takes ~23 seconds to be ready (Dec
    2, 2026 re-test: both deliveries for the cold-start test issue
    timed out at 10s), so the receiver never sees the payload. This
    pull is the guarantee underneath: it lists the open
    `crew-task` issues and admits any with no dispatch row, then
    starts the batch Job. The receiver runs it on startup (the
    startup-pull); `--reconcile` runs it as a manual one-shot.
    GitHub state selects the work, not audit history (see
    _poll_tasks): a closed issue is done, an on-hold issue is
    excluded by list_task_issues, and issue #1 carries no
    crew-task label. A recorded synthetic UUID is left alone:
    the same snapshot must not enqueue work again on each wake.
    A failed Job
    start leaves the row for the liveness run (admit-first), and
    the run exits 1 so the failure is visible. Before admitting
    anything new, the run also clears stuck work: a batch already
    admitted whose Job never started (or died) is retried first,
    so it does not sit behind new work. Liveness is the backstop
    for a batch that sits fallow with no wake arriving within 30
    minutes — this check covers the wake, liveness covers the
    silence. A failed stuck check or restart leaves the batch for
    liveness; it does not fail the run, because the batch is not
    this run's work — admitting new issues is. The run also
    reconciles blocked tasks before listing (issue #490): a closed
    stalled source whose blockers have landed is re-opened here, so
    the same wake admits it. That reconcile used to run only in the
    local _poll_tasks loop, which no deployed path runs; liveness
    cannot take it over, because it carries no GitHub credential.
    Like the stuck check, a failed blocked reconcile is best
    effort — it warns and retries on the next wake.
    """
    log = logging.getLogger("crew")
    dispatcher = dispatcher or build_dispatcher(config)
    # Clear stuck work before admitting new work.
    try:
        if dispatcher.recover(lambda name: jobs.execution_status(config, name)):
            log.info("startup reconcile: restarted stuck batch")
    except JobError as exc:
        # Best effort: keep admitting new issues if recovery fails.
        log.error("startup reconcile: could not recover batch: %s", exc)
    try:
        reconcile_blocked_tasks(config.repo)
    except Exception as exc:  # noqa: BLE001 - reconcile again next wake
        log.warning("could not reconcile blocked tasks: %s", exc)
    try:
        issues = list_task_issues(config.repo)
    except Exception as exc:  # noqa: BLE001 - a failed read leaves the batch pending
        log.error("could not list task issues: %s", exc)
        return 1
    admitted = 0
    failed_start = False
    for issue in issues:
        number = issue["number"]
        delivery = _reconcile_delivery(config.repo, number, issue["task"])
        row, _ = dispatcher.store.get(delivery)
        if row is not None:
            continue
        try:
            dispatcher.admit(delivery, number, task_generation(issue["task"]))
        except (ValueError, TableError) as exc:
            log.error("could not admit task #%s: %s", number, exc)
            return 1
        _record(ledger, "reconcile_admit", issue_number=number, delivery=delivery)
        log.info("reconciled task #%s (delivery %s)", number, delivery)
        admitted += 1
        try:
            dispatcher.start_current(delivery)
        except JobError as exc:
            # Admit-first: the row is safe, and the liveness run
            # starts the batch. The run still exits 1 so the
            # failed start is visible in the Job's history.
            log.error("could not start the Job for task #%s: %s", number, exc)
            failed_start = True
    if failed_start:
        return 1
    log.info("reconcile: admitted %s task(s)", admitted)
    return 0


def _run_loop(config, ledger, task):
    log = logging.getLogger("crew")

    _init_spend(config, ledger)

    # One-shot mode: an explicit task runs once and exits.
    if task:
        if reason := stop_reason(spent_usd(), config.budget_limit_usd, config.deadline_iso):
            log.info("stopping: %s", reason)
            return 0
        return run_one_task(config, ledger, task)

    # Loop mode: default task first, then the issue queue, until the
    # credit/deadline stop rule fires.
    interval = poll_seconds()
    while True:
        if isinstance(ledger, TableLedger):
            ledger.check()
        reason = stop_reason(
            spent_usd(), config.budget_limit_usd, config.deadline_iso
        )
        if reason:
            log.info("stopping: %s", reason)
            return 0
        batch = _poll_tasks(config, ledger, config.max_tasks_per_poll)
        if not batch:
            log.info("no task queued, sleeping %ss", interval)
        for picked in batch:
            if reason := stop_reason(
                spent_usd(), config.budget_limit_usd, config.deadline_iso
            ):
                log.info("stopping: %s", reason)
                return 0
            if picked["number"] is not None:
                try:
                    if not task_issue_runnable(config.repo, picked["number"], picked["task"]):
                        continue
                except Exception as exc:  # noqa: BLE001 - fail closed until next poll
                    log.warning("could not recheck task #%s: %s", picked["number"], exc)
                    continue
            log.info("picked up task: %s", picked["task"][:120])
            run_one_task(config, ledger, picked["task"], issue_number=picked["number"],
                         **({"workflow_text": picked["workflow_text"]} if "workflow_text" in picked else {}))
        if isinstance(ledger, TableLedger):
            ledger.wake.wait(interval)
        else:
            time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
