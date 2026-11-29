"""Feedback channel: GitHub issues in the crew repo.

The crew reports progress and asks questions via issues and never blocks
waiting for an answer. When a task finishes, `report_done` posts a
"done" issue update.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
from datetime import datetime

from .tools import _check_repo, _child_env, _run, _valid_sha

# Label an issue carries when it is a task for the crew to pick up.
TASK_LABEL = "crew-task"

# Label a stalled task issue carries, so its status shows on the
# original issue itself instead of only in a separate "[crew]
# Stalled:" issue. GitHub's red.
STALLED_LABEL = "stalled"
STALLED_LABEL_DESCRIPTION = "Task stalled; see the crew's comment for the reason"
STALLED_LABEL_COLOR = "d73a4a"

# Prefix of the title of a "done" issue posted by report_done().
DONE_TITLE_PREFIX = "[crew] Done: "

# Prefix of the title of a "stalled" issue posted by report_stalled().
# A stalled task is NOT done: the run hit the round/reset cap, so the
# issue asks for a refined task instead of claiming completion.
STALLED_TITLE_PREFIX = "[crew] Stalled: "


# GitHub caps issue titles at 256 characters. The task string is the
# full issue title plus body, so a stalled/done title built from it
# blows past the cap and `gh issue create` fails with a GraphQL
# error ("Title is too long"). Truncate the title to the cap; the
# body still carries the full task text.
GITHUB_TITLE_MAX_LENGTH = 256


def _issue_title(prefix: str, task: str) -> str:
    """An issue title that fits GitHub's 256-character cap."""
    return f"{prefix}{task}"[:GITHUB_TITLE_MAX_LENGTH]


def task_text(title: str, body: str = "") -> str:
    """The task string for an issue: title, plus body when there is one.

    This exact string is what the crew runs and what lands in the ledger,
    so the loop can tell a queued task from one already finished.
    """
    title = title.strip()
    body = (body or "").strip()
    return f"{title}\n\n{body}" if body else title


def _gh_json(repo: str, args: list[str]) -> list[dict]:
    """Run `gh` with `--json` and parse its stdout as a JSON list.

    Raises RuntimeError on a non-zero exit or unparsable output. Uses
    subprocess directly (not tools._run) because issue bodies can exceed
    _run's output cap and truncate the JSON.
    """
    proc = subprocess.run(
        ["gh", *args, "--repo", repo],
        capture_output=True, text=True, timeout=60, env=_child_env(),
    )
    out = (proc.stdout + proc.stderr).strip()
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh {' '.join(args[:2])} failed (exit {proc.returncode}): "
            f"{out[:500]}"
        )
    try:
        parsed = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"could not parse gh output: {exc}")
    if not isinstance(parsed, list):
        raise RuntimeError("gh output was not a JSON list")
    return parsed


def _gh(repo: str, args: list[str]) -> str:
    """Run `gh` and return its stdout, stripped.

    Raises RuntimeError on a non-zero exit. Direct subprocess (not
    tools._run): comment bodies carry the full run summary and can
    exceed _run's output cap.
    """
    proc = subprocess.run(
        ["gh", *args, "--repo", repo],
        capture_output=True, text=True, timeout=60, env=_child_env(),
    )
    out = (proc.stdout + proc.stderr).strip()
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh {' '.join(args[:2])} failed (exit {proc.returncode}): "
            f"{out[:500]}"
        )
    return proc.stdout.strip()


def comment_on_task_issue(repo: str, issue_number: int, body: str) -> str:
    """Comment on a task issue. Returns the comment URL.

    Direct subprocess, not tools._run: the body is the full run
    summary and can exceed _run's output cap.
    """
    _check_repo(repo)
    return _gh(
        repo,
        ["issue", "comment", str(issue_number), "--body", body],
    )


def close_task_issue(repo: str, issue_number: int, comment: str) -> str:
    """Close the original task issue with an outcome comment."""
    _check_repo(repo)
    if type(issue_number) is not int or issue_number < 1:
        raise ValueError("issue number must be a positive integer")
    return _gh(repo, ["issue", "close", str(issue_number), "--comment", comment])


def requeue_task_issue(repo: str, issue_number: int, sign_off: dict) -> str:
    """Apply a recorded rejection to its source task issue, preserving existing text."""
    _check_repo(repo)
    if type(issue_number) is not int or issue_number < 1:
        raise ValueError("issue number must be a positive integer")
    pr, head = sign_off.get("pr_number"), sign_off.get("head_sha")
    timestamp, notes = sign_off.get("ts"), sign_off.get("notes")
    if (
        sign_off.get("issue_number") != issue_number
        or sign_off.get("verdict") != "changes_requested"
        or type(pr) is not int or pr < 1 or not _valid_sha(head)
        or not isinstance(timestamp, str) or not isinstance(notes, str)
        or datetime.fromisoformat(timestamp).tzinfo is None
    ):
        raise ValueError("expected a recorded changes_requested review for the source issue")

    cmd = ["gh", "api", "--hostname", "github.com", f"repos/{repo}/issues/{issue_number}"]
    issue = json.loads(_run(cmd, raw_stdout=True))
    labels = {label["name"] for label in issue["labels"]}
    if "pull_request" in issue or TASK_LABEL not in labels:
        raise ValueError("source issue must be labelled crew-task and not be a PR")

    prefix = (
        f"## Re-queue notes\n\n- Verdict: CHANGES_REQUESTED\n- Reviewed at: {timestamp}\n"
        f"- PR: https://github.com/{repo}/pull/{pr}\n- Head SHA: `{head}`\n\n{notes}\n\n"
    )
    body = issue["body"] or ""
    fields = []
    if not body.startswith(prefix):
        fields += ["-f", f"body={prefix}{body}"]
    if issue["state"] == "closed":
        fields += ["-f", "state=open"]
    if fields:
        _run([*cmd, "--method", "PATCH", *fields], raw_stdout=True)
    if STALLED_LABEL in labels:
        _gh(repo, ["issue", "edit", str(issue_number), "--remove-label", STALLED_LABEL])
    return issue["html_url"]


def ensure_label(repo: str, label: str, description: str, color: str) -> None:
    """Create a label, or update it when it already exists (`--force`).

    Raises on a gh failure; the caller decides whether that is fatal.
    """
    _check_repo(repo)
    _gh(
        repo,
        ["label", "create", label, "--description", description,
         "--color", color, "--force"],
    )


def tag_task_stalled(repo: str, issue_number: int) -> None:
    """Tag a task issue `stalled`. Best-effort: never raises.

    Settlement must never fail because labeling did, and the comment
    on the issue is the important part — a labeling failure warns
    and the run goes on without the tag.
    """
    log = logging.getLogger("crew.feedback")
    try:
        ensure_label(
            repo, STALLED_LABEL, STALLED_LABEL_DESCRIPTION, STALLED_LABEL_COLOR
        )
    except Exception as exc:  # noqa: BLE001 - labeling is best-effort
        log.warning("could not ensure stalled label: %s", exc)
        return
    try:
        _gh(repo, ["issue", "edit", str(issue_number),
                   "--add-label", STALLED_LABEL])
    except Exception as exc:  # noqa: BLE001 - labeling is best-effort
        log.warning("could not tag issue #%s stalled: %s", issue_number, exc)


def list_task_issues(repo: str) -> list[dict]:
    """Open issues labelled `crew-task`, oldest first.

    Each entry: {"number": int, "title": str, "body": str, "task": str}.
    `gh issue list` returns newest first, so the list is reversed.
    """
    _check_repo(repo)
    rows = _gh_json(
        repo,
        ["issue", "list", "--label", TASK_LABEL, "--state", "open",
         # 100, not 20: the list is newest-first and reversed to
         # oldest-first, so a 20-cap would hide the oldest tasks
         # once the queue passed 20 — exactly the tasks the loop
         # should run first.
         "--limit", "100", "--json", "number,title,body"],
    )
    out = [
        {
            "number": row.get("number"),
            "title": row.get("title", ""),
            "body": row.get("body", ""),
            "task": task_text(row.get("title", ""), row.get("body", "")),
        }
        for row in rows
    ]
    out.reverse()
    return out


def list_done_tasks(repo: str) -> set[str]:
    """Task strings that already have an open "[crew] Done:" issue.

    The ledger lives in the container's filesystem and does not survive
    a replica restart, so the done issues on GitHub are the durable
    record of what is finished. The caller strips the title prefix to
    recover the task string.
    """
    _check_repo(repo)
    rows = _gh_json(
        repo,
        ["issue", "list", "--state", "open", "--search", DONE_TITLE_PREFIX,
         "--limit", "50", "--json", "title"],
    )
    done = set()
    for row in rows:
        title = row.get("title", "")
        if title.startswith(DONE_TITLE_PREFIX):
            done.add(title[len(DONE_TITLE_PREFIX):])
    return done


def open_issue(repo: str, title: str, body: str) -> str:
    """Open an issue. Returns the issue URL."""
    _check_repo(repo)
    return _run(
        ["gh", "issue", "create", "--repo", repo,
         "--title", title, "--body", body]
    )


def comment_issue(repo: str, issue_number: int, body: str) -> str:
    """Comment on an issue."""
    _check_repo(repo)
    return _run(
        ["gh", "issue", "comment", str(issue_number),
         "--repo", repo, "--body", body]
    )


def ask_question(repo: str, question: str, context: str = "") -> str:
    """Ask the repo owner a question via an issue. Fire-and-forget: the
    crew keeps working and never waits for a reply."""
    body = question if not context else f"{question}\n\nContext:\n{context}"
    return open_issue(repo, f"[crew] Question: {question[:80]}", body)


def done_issue_payload(task: str, summary: str, pr_url: str = "") -> dict:
    """Pure payload for a "done" issue: title, body, labels. No gh call."""
    if not task:
        raise ValueError("task must not be empty")
    if not summary:
        raise ValueError("summary must not be empty")
    lines = [f"Task finished: {task}", "", summary]
    if pr_url:
        lines += ["", f"PR: {pr_url}"]
    return {
        "title": _issue_title(DONE_TITLE_PREFIX, task),
        "body": "\n".join(lines),
        "labels": ["done"],
    }


_REPORT_MARKER = "<!-- crew-settlement: "
_REPORT_BODY_PREFIXES = {
    DONE_TITLE_PREFIX: "Task finished: ",
    STALLED_TITLE_PREFIX: "Task stalled: ",
}


def _post_settlement(
    repo: str, task: str, payload: dict, prefix: str, issue_number: int | None
) -> str:
    """Update the current report and close any superseded reports."""
    _check_repo(repo)
    if issue_number is not None and (type(issue_number) is not int or issue_number < 1):
        raise ValueError("issue number must be a positive integer")
    key = (
        f"issue:{issue_number}" if issue_number is not None
        else f"task:{hashlib.sha256(task.encode('utf-8')).hexdigest()}"
    )
    marker = f"{_REPORT_MARKER}{key} -->"
    report_body = f"{marker}\n\n{payload['body']}"

    # A task marker is not proof of authorship. With no trusted account,
    # create the report without touching any existing issue.
    raw_id = os.environ.get("CREW_GITHUB_USER_ID", "").strip()
    try:
        crew_id = int(raw_id) if raw_id.isascii() and raw_id.isdecimal() else 0
    except ValueError:
        crew_id = 0
    if crew_id <= 0:
        return open_issue(repo, payload["title"], report_body)

    # The issues endpoint is paginated and does not rely on search indexing,
    # which can lag behind a just-created report.
    # shortcut: lookup and create are separate in the single-replica crew;
    # serialize settlement if concurrent workers are introduced.
    pages = json.loads(_run([
        "gh", "api", "--paginate", "--slurp",
        f"repos/{repo}/issues?state=open&per_page=100",
    ], raw_stdout=True))
    matches = []
    for page in pages:
        for row in page:
            author = row.get("user")
            author_id = author.get("id") if isinstance(author, dict) else None
            if type(author_id) is not int or author_id != crew_id:
                continue
            if (
                "pull_request" in row or row["number"] == issue_number
                or any(label["name"] == TASK_LABEL for label in row["labels"])
            ):
                continue
            title, body = row["title"], row["body"] or ""
            for outcome, body_prefix in _REPORT_BODY_PREFIXES.items():
                if not title.startswith(outcome):
                    continue
                if body.startswith(_REPORT_MARKER):
                    matched = body.split("\n", 1)[0] == marker
                else:
                    # At the cap, a truncated title and a paragraph break
                    # in the task can look like the end of a legacy report's task.
                    full_title = f"{outcome}{task}"
                    matched = (
                        len(full_title) < GITHUB_TITLE_MAX_LENGTH
                        and title == full_title
                        and body.startswith(f"{body_prefix}{task}\n\n")
                    )
                if matched:
                    matches.append((outcome, row))
                break

    current = next((row for outcome, row in matches if outcome == prefix), None)
    if current is None:
        url = open_issue(repo, payload["title"], report_body)
    else:
        url = current["html_url"]
        comment_on_task_issue(repo, current["number"], payload["body"])
    for _, row in matches:
        if row is not current:
            close_task_issue(repo, row["number"], f"Superseded by {url}")
    return url


def report_done(
    repo: str, task: str, summary: str, pr_url: str = "", *, issue_number: int | None = None
) -> str:
    """Post or update the open "done" report for a task."""
    payload = done_issue_payload(task, summary, pr_url)
    return _post_settlement(repo, task, payload, DONE_TITLE_PREFIX, issue_number)


def stalled_issue_payload(task: str, summary: str, reason: str = "cap") -> dict:
    """Pure payload for a "stalled" issue: title, body, labels. No gh call.

    The reason describes the gate that stopped the attempt.
    """
    if not task:
        raise ValueError("task must not be empty")
    if not summary:
        raise ValueError("summary must not be empty")
    if reason == "review":
        why = (
            "The reviewer requested changes, so this task is not done "
            "and is not retried automatically. Re-queue it with a new "
            "crew-task issue once the review notes below are addressed."
        )
    elif reason in ("planner_unverified", "builder_no_pr", "builder_no_action"):
        details = {
            "planner_unverified": "The planner could not verify the files in its plan.",
            "builder_no_pr": "The builder did not produce a verifiable committed PR.",
            "builder_no_action": "The builder made no tool calls after its retries.",
        }
        why = f"{details[reason]} This task is not done and is not retried automatically."
    elif reason == "no_review":
        why = (
            "No fresh matching review was recorded, so nothing "
            "shipped and this task is not done. It is not retried "
            "automatically. Re-queue it with a refined crew-task issue."
        )
    elif reason == "review_unavailable":
        why = (
            "The sign-off ledger or current PR could not be verified, so the review status "
            "is unknown and this task is not marked done. Check the ledger "
            "and any PR from this run before re-queuing the task."
        )
    else:
        why = (
            "The run hit the round/reset cap before finishing, so this task "
            "is not done and is not retried automatically. Re-queue it with "
            "a refined crew-task issue (narrower scope, or a higher "
            "CREW_MAX_ROUNDS)."
        )
    lines = [
        f"Task stalled: {task}",
        "",
        summary,
        "",
        why,
    ]
    return {
        "title": _issue_title(STALLED_TITLE_PREFIX, task),
        "body": "\n".join(lines),
        "labels": ["stalled"],
    }


def report_stalled(
    repo: str, task: str, summary: str, reason: str = "cap", *, issue_number: int | None = None
) -> str:
    """Post or update the open "stalled" report for a task."""
    payload = stalled_issue_payload(task, summary, reason=reason)
    return _post_settlement(repo, task, payload, STALLED_TITLE_PREFIX, issue_number)


__all__ = [
    "open_issue", "comment_issue", "comment_on_task_issue", "close_task_issue", "ensure_label",
    "tag_task_stalled", "ask_question", "report_done",
    "report_stalled", "done_issue_payload", "stalled_issue_payload",
    "task_text", "list_task_issues",
    "list_done_tasks", "TASK_LABEL", "STALLED_LABEL",
    "STALLED_LABEL_DESCRIPTION", "STALLED_LABEL_COLOR",
    "DONE_TITLE_PREFIX", "STALLED_TITLE_PREFIX",
]
