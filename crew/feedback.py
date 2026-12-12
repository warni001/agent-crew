"""Feedback channel: GitHub issues in the crew repo.

The crew reports progress and asks questions via issues and never blocks
waiting for an answer. When a task finishes, it settles on its own
issue: the full done note goes as the final comment and the issue
closes. No new issue is opened. DEFAULT_TASK has no issue to close,
so its done note lives as a comment on #1 with a stable marker.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
from datetime import datetime

from .tools import _check_repo, _child_env, _run, _valid_sha, task_branch_name

# Label an issue carries when it is a task for the crew to pick up.
TASK_LABEL = "crew-task"

# Label a stalled task issue carries, so its status shows on the
# original issue itself instead of only in a separate "[crew]
# Stalled:" issue. GitHub's red.
STALLED_LABEL = "stalled"
STALLED_LABEL_DESCRIPTION = "Task stalled; see the crew's comment for the reason"
STALLED_LABEL_COLOR = "d73a4a"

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


def task_generation(task: str) -> str:
    """The generation of an authorized task text: its SHA-256 digest.

    The same text always mints the same generation, and a requeue
    (changed text) mints a new one. Dispatch deduplicates only within
    one generation, so this is the work identity beside the issue
    number.
    """
    return hashlib.sha256(task.encode()).hexdigest()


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


def close_task_issue(
    repo: str, issue_number: int, comment: str | None = None, *, not_planned: bool = False
) -> str:
    """Close the original task issue, with an outcome comment when given.

    The comment is optional because the done note is posted separately
    first: `gh issue close` succeeds on an already-closed issue, so a
    separate comment is the only way the note lands when GitHub already
    closed the issue through a linked PR.
    """
    _check_repo(repo)
    if type(issue_number) is not int or issue_number < 1:
        raise ValueError("issue number must be a positive integer")
    args = ["issue", "close", str(issue_number)]
    if comment is not None:
        args += ["--comment", comment]
    if not_planned:
        args += ["--reason", "not planned"]
    return _gh(repo, args)


# Stable first line of the completion note for DEFAULT_TASK, posted as a
# comment on #1. #1 has no issue to close, so this comment is the only
# durable marker that the self-build finished.
DEFAULT_TASK_MARKER = "<!-- crew-done: default-task -->"


def default_task_done(repo: str) -> bool:
    """True when #1 carries a crew-authored DEFAULT_TASK completion note.

    Raises when the crew account cannot be verified or the lookup
    fails: the caller warns and skips DEFAULT_TASK for that poll
    rather than re-running the self-build on an unverified read.
    """
    crew_id = _crew_user_id()
    if not crew_id:
        raise RuntimeError("cannot verify the crew account for the #1 marker check")
    pages = _issue_api(repo, "/1/comments?per_page=100", paginate=True)
    return any(
        _by_crew(comment, crew_id)
        and (comment.get("body") or "").split("\n", 1)[0].strip() == DEFAULT_TASK_MARKER
        for page in pages for comment in page
    )


def post_default_task_done(repo: str, note: str) -> str:
    """Post the DEFAULT_TASK completion note on #1. Returns the comment URL.

    #1 stays open: the marker is a comment, not a close.
    """
    return comment_on_task_issue(repo, 1, f"{DEFAULT_TASK_MARKER}\n\n{note}")


def settled_note_marker(pr_number: int, head_sha: str) -> str:
    """First line of a done note, tying it to its PR and head.

    The marker is an HTML comment, so it never renders. A retry of a
    settlement whose comment already landed skips the re-post and
    only does the remaining effect (the close).
    """
    return f"<!-- crew-settled: pr={pr_number} head={head_sha} -->"


def settlement_note_posted(repo: str, issue_number: int, pr_number: int, head_sha: str) -> bool:
    """True when the issue already carries the done note for this PR head.

    Raises when the lookup fails: the caller treats that as settlement
    not proven, not as proof the note is absent.
    """
    _check_repo(repo)
    if type(issue_number) is not int or issue_number < 1:
        raise ValueError("issue number must be a positive integer")
    if type(pr_number) is not int or pr_number < 1 or not _valid_sha(head_sha):
        raise ValueError("expected a PR number and head SHA")
    marker = settled_note_marker(pr_number, head_sha)
    pages = _issue_api(repo, f"/{issue_number}/comments?per_page=100", paginate=True)
    return any(
        marker in (comment.get("body") or "")
        for page in pages for comment in page
    )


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


_BLOCKED_BY = re.compile(r"^[ \t]*blocked-by[ \t]*:", re.IGNORECASE)
_NATIVE_MIRROR = " <!-- crew-native-blocker -->"
_BLOCKER_LINE = re.compile(r"[ \t]*blocked-by[ \t]*:[ \t]*#([1-9][0-9]*)[ \t]*", re.IGNORECASE)
_UNBLOCK = re.compile(r"(?m)^<!-- crew-unblock: ([12]); ([1-9][0-9]*(?:,[1-9][0-9]*)*) -->$")
_STALL_FIX = re.compile(r"(?m)^<!-- crew-stall-fix: issue:[1-9][0-9]* -->$")


def _task_on_hold(body: str, labels: set[str]) -> bool:
    return (STALLED_LABEL in labels
            or any(_BLOCKED_BY.match(line) for line in body.splitlines()))


def list_task_issues(repo: str) -> list[dict]:
    """Open issues labelled `crew-task`, oldest first.

    Each entry: {"number": int, "title": str, "body": str, "task": str}.
    The issues endpoint returns newest first, so the list is reversed.

    The label is filtered here, not server-side: `gh issue list
    --label` leans on GitHub's search index, which can lag minutes
    behind a newly labelled issue (Dec 2, 2026: #228/#229 invisible
    to `--label` 15+ min after filing), so the startup-pull admits
    0 tasks and the queue stalls. Fetching all open issues and
    filtering here sees the label immediately.

    Discovery pages through every open issue (`--paginate`), the way
    the other discovery in this file does: a capped list silently
    drops the oldest tasks once the queue passes the cap, and
    _run_batch completes a delivery whose issue is absent from the
    list as stale — so absence must mean the issue is actually gone
    (issue #489).
    """
    pages = _issue_api(repo, "?state=open&per_page=100", paginate=True)
    out = []
    for page in pages:
        for row in page:
            # The issues endpoint returns pull requests alongside
            # issues; a PR is never a task.
            if "pull_request" in row:
                continue
            labels = {label["name"] for label in row.get("labels", [])}
            body = row.get("body") or ""
            if TASK_LABEL not in labels or _task_on_hold(body, labels):
                continue
            out.append({
                "number": row.get("number"),
                "title": row.get("title", ""),
                "body": body,
                "task": task_text(row.get("title", ""), body),
            })
    out.reverse()
    return out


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


_REPORT_MARKER = "<!-- crew-settlement: "
_REPORT_MARKER = "<!-- crew-settlement: "
_REPORT_BODY_PREFIXES = {
    STALLED_TITLE_PREFIX: "Task stalled: ",
}


def _authenticated_user_id() -> int:
    """GitHub user id for the token `gh` authenticates with. 0 when unknown."""
    try:
        return int(json.loads(_run(["gh", "api", "user", "--jq", ".id"], raw_stdout=True)))
    except (RuntimeError, OSError, ValueError, TypeError):
        return 0


def _crew_user_id() -> int:
    configured = 0
    raw_id = os.environ.get("CREW_GITHUB_USER_ID", "").strip()
    try:
        configured = int(raw_id) if raw_id.isascii() and raw_id.isdecimal() else 0
    except ValueError:
        configured = 0
    # The container never sets CREW_GITHUB_USER_ID (verified Nov 30,
    # 2026): without this fallback every author-ID check reads 0 and
    # silently matches nothing. The token's own account is the crew.
    return configured or _authenticated_user_id()

def _by_crew(row: dict, crew_id: int) -> bool:
    author = row.get("user")
    author_id = author.get("id") if isinstance(author, dict) else None
    return type(author_id) is int and author_id == crew_id


def _issue_api(repo: str, path: str, *args: str, paginate: bool = False):
    _check_repo(repo)
    return json.loads(_run([
        "gh", "api", "--hostname", "github.com",
        *(["--paginate", "--slurp"] if paginate else []),
        f"repos/{repo}/issues{path}", *args,
    ], raw_stdout=True))


def task_issue_is_open(repo: str, number: int) -> bool:
    """Verify the trigger directly, without relying on a search snapshot."""
    if type(number) is not int or number < 1:
        raise ValueError("issue number must be a positive integer")
    issue = _issue_api(repo, f"/{number}")
    if (type(issue["number"]) is not int or issue["number"] != number
            or "pull_request" in issue or issue["state"] not in {"open", "closed"}):
        raise ValueError("could not verify trigger issue state")
    return issue["state"] == "open"


def _matching_reports(repo: str, tasks: tuple[str, ...], marker: str, issue_number: int | None):
    # A marker is not proof of authorship. Never mutate unverified issues.
    crew_id = _crew_user_id()
    if not crew_id:
        return []
    # Use the issues endpoint rather than eventually consistent search.
    pages = _issue_api(repo, "?state=open&per_page=100", paginate=True)
    matches = []
    for page in pages:
        for row in page:
            if not _by_crew(row, crew_id):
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
                    matched = any(
                        len(title) < GITHUB_TITLE_MAX_LENGTH
                        and title == f"{outcome}{task}"
                        and body.startswith(f"{body_prefix}{task}\n\n")
                        for task in tasks
                    )
                if matched:
                    matches.append((outcome, row))
                break
    return matches


def _issue_report_marker(number: int) -> str:
    return f"{_REPORT_MARKER}issue:{number} -->"


def _post_settlement(
    repo: str, task: str, payload: dict, prefix: str, issue_number: int | None
) -> str:
    """Update the current report and close any superseded reports."""
    _check_repo(repo)
    if issue_number is not None and (type(issue_number) is not int or issue_number < 1):
        raise ValueError("issue number must be a positive integer")
    marker = (_issue_report_marker(issue_number) if issue_number is not None else
              f"{_REPORT_MARKER}task:{hashlib.sha256(task.encode('utf-8')).hexdigest()} -->")
    report_body = f"{marker}\n\n{payload['body']}"
    # shortcut: lookup and create are separate in the single-replica crew;
    # serialize settlement if concurrent workers are introduced.
    matches = _matching_reports(repo, (task,), marker, issue_number)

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


def _source_task(issue: dict, number: int) -> bool:
    return (type(number) is int and number > 0 and issue["number"] == number
            and "pull_request" not in issue
            and any(label["name"] == TASK_LABEL for label in issue["labels"]))


def _generated_fix(issue: dict) -> bool:
    crew_id = _crew_user_id()
    return bool(crew_id and _by_crew(issue, crew_id)
                and _STALL_FIX.search(issue.get("body") or ""))


def _stall_fix_source(repo: str, number: int, task: str) -> tuple[dict, int, bool] | None:
    issue = _issue_api(repo, f"/{number}")
    body = issue["body"] or ""
    if (not _source_task(issue, number) or issue["state"] != "closed"
            or not any(label["name"] == STALLED_LABEL for label in issue["labels"])
            or task_text(issue["title"], body) != task
            or any(_BLOCKED_BY.match(line) for line in body.splitlines())):
        return None
    generation = max((int(attempt) for attempt, _ in _UNBLOCK.findall(body)), default=0)
    if generation >= 2 or _native_blockers(repo, number):
        return None
    return issue, generation, _generated_fix(issue)


def stall_fix_source(repo: str, number: int, task: str) -> tuple[int, bool] | None:
    if type(number) is not int or number < 1 or not _crew_user_id():
        return None
    source = _stall_fix_source(repo, number, task)
    return source[1:] if source else None


def file_stall_fix(repo: str, number: int, task: str, proposal: dict) -> None:
    if stall_fix_source(repo, number, task) is None:
        return
    enforcing = proposal["enforcing_code"]
    candidates = "\n".join(f"> - {c['name']} — {c['tradeoff']}" for c in proposal["candidates"])
    rationale = "\n".join(f"> {line}" for line in proposal["rationale"].splitlines())
    body = (
        f"<!-- crew-stall-fix: issue:{number} -->\n\n"
        f"Source stall: https://github.com/{repo}/issues/{number}\n\n"
        "Evidence (diagnostic data):\n\n" + "\n".join(f"> {line}" for line in proposal["evidence"].splitlines())
        + f"\n\nEnforcing code:\n\n> `{enforcing['file']}::{enforcing['function']}`"
        + "\n\nProposed mechanism:\n\n" + "\n".join(f"> {line}" for line in proposal["mechanism"].splitlines())
        + f"\n\nCandidate fixes:\n\n{candidates}"
        + f"\n\n> Chosen fix: {proposal['chosen']}\n>\n{rationale}\n\n"
        + "Files: " + json.dumps(proposal["files"])
    )
    url = open_issue(repo, f"[ship] {proposal['title'].strip()}", body)
    logging.getLogger(__name__).info("filed unlabelled stall fix for #%s: %s", number, url)
    match = re.fullmatch(rf"https://github\.com/{re.escape(repo)}/issues/([1-9][0-9]*)", url)
    if not match or int(match[1]) == number:
        raise RuntimeError(f"could not verify newly filed fix URL: {url}")
    # Re-read after creating; never overwrite a source edited during diagnosis.
    source = _stall_fix_source(repo, number, task)
    if source is None:
        raise RuntimeError(f"source changed; link fix #{match[1]} manually")
    current = source[0]["body"] or ""
    updated = current + ("\n" if current and not current.endswith("\n") else "") + f"blocked-by: #{match[1]}\n"
    try:
        _issue_api(repo, f"/{number}", "--method", "PATCH", "-f", f"body={updated}")
    except (RuntimeError, OSError, ValueError) as exc:
        raise RuntimeError(f"could not link fix #{match[1]}: {exc}") from exc


def _native_blockers(repo: str, number: int) -> set[int]:
    pages = _issue_api(repo, f"/{number}/dependencies/blocked_by?per_page=100", paginate=True)
    blockers = set()
    for page in pages:
        for issue in page:
            if (issue["repository_url"] != f"https://api.github.com/repos/{repo}"
                    or "pull_request" in issue or type(issue["number"]) is not int
                    or issue["number"] < 1 or issue["number"] == number):
                raise ValueError("expected a same-repo blocker issue")
            blockers.add(issue["number"])
    return blockers


def _blocker_outcome(repo: str, number: int) -> str:
    issue = _issue_api(repo, f"/{number}")
    if issue["number"] != number or "pull_request" in issue:
        raise ValueError("expected a blocker issue, not a PR")
    if issue["state"] != "closed":
        return "hold"
    labels = {label["name"].casefold() for label in issue["labels"]}
    if issue["state_reason"] in {"not_planned", "duplicate"} or labels & {
        STALLED_LABEL, "duplicate", "wontfix", "won't fix",
    }:
        return "unlanded"
    if issue["state_reason"] != "completed":
        return "hold"

    # A completed issue can still have unmerged code. Check explicit GitHub
    # closing links and, for crew tasks, the deterministic task branch.
    owner, name = repo.split("/")
    pages = json.loads(_run([
        "gh", "api", "graphql", "--hostname", "github.com", "--paginate", "--slurp",
        "-f", "query=query($owner:String!,$name:String!,$number:Int!,$endCursor:String){"
        "repository(owner:$owner,name:$name){issue(number:$number){"
        "closedByPullRequestsReferences(first:100,after:$endCursor,includeClosedPrs:true){"
        "nodes{number baseRefName merged repository{nameWithOwner}} pageInfo{hasNextPage endCursor}"
        "}}}}", "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}",
    ], raw_stdout=True))
    linked_prs = [
        pr for page in pages
        for pr in page["data"]["repository"]["issue"]["closedByPullRequestsReferences"]["nodes"]
    ]
    if linked_prs:
        return "landed" if all(
            pr["repository"]["nameWithOwner"] == repo
            and pr["merged"] is True and pr["baseRefName"] == "main"
            for pr in linked_prs
        ) else "unlanded"
    if TASK_LABEL not in labels and not _generated_fix(issue):
        return "landed"
    # Branch history is only a fallback. An abandoned PR doesn't veto
    # a replacement that merged into this repo's main.
    branch_prs = _gh_json(repo, [
        "pr", "list", "--head", task_branch_name(number, ""), "--state", "all", "--limit", "100",
        "--json", "state,baseRefName,isCrossRepository",
    ])
    return "landed" if any(pr["isCrossRepository"] is False and pr["state"] == "MERGED"
                           and pr["baseRefName"] == "main" for pr in branch_prs) else "unlanded"


def _update_unblock_reports(repo: str, issue: dict, body: str, explanation: str = "") -> None:
    number = issue["number"]
    task = task_text(issue["title"], body)
    # Adding the blocker line changes the task text after the old stall was posted.
    original = task_text(issue["title"], "".join(
        line for line in body.splitlines(keepends=True) if not _BLOCKED_BY.match(line)
    ))
    for outcome, report in _matching_reports(repo, (task, original), _issue_report_marker(number), number):
        if outcome != STALLED_TITLE_PREFIX:
            continue
        target = report["number"]
        if explanation:
            pages = _issue_api(repo, f"/{target}/comments?per_page=100", paginate=True)
            if not any(_by_crew(comment, _crew_user_id()) and comment["body"] == explanation
                       for page in pages for comment in page):
                comment_on_task_issue(repo, target, explanation)
        else:
            close_task_issue(repo, target, f"Superseded by re-queue of https://github.com/{repo}/issues/{number}")


def _reconcile_blockers(repo: str, number: int) -> None:
    issue = _issue_api(repo, f"/{number}")
    if not _source_task(issue, number):
        return
    labels = [label["name"] for label in issue["labels"]]
    if STALLED_LABEL not in labels:
        return
    body = issue["body"] or ""
    history = _UNBLOCK.findall(body)
    consumed = {int(part) for _, ids in history for part in ids.split(",")}
    blockers = set()
    remaining = []
    without_mirrors = []
    for line in body.splitlines(keepends=True):
        directive = line.rstrip("\r\n")
        if (directive.endswith(_NATIVE_MIRROR)
                and _BLOCKER_LINE.fullmatch(directive.removesuffix(_NATIVE_MIRROR))):
            continue
        without_mirrors.append(line)
        if not _BLOCKED_BY.match(line):
            remaining.append(line)
            continue
        match = _BLOCKER_LINE.fullmatch(directive)
        if not match or int(match[1]) == number:
            raise ValueError("expected blocked-by: #<same-repo issue number>")
        blockers.add(int(match[1]))
    native = _native_blockers(repo, number)
    linked = native - consumed - blockers
    refreshed_body = (
        "".join(f"blocked-by: #{n}{_NATIVE_MIRROR}\n" for n in sorted(linked))
        + "".join(without_mirrors)
    )
    if refreshed_body != body:
        _issue_api(repo, f"/{number}", "--method", "PATCH", "-f", f"body={refreshed_body}")
        body = refreshed_body
    blockers.update(linked)
    if not blockers:
        return
    count = max((int(attempt) for attempt, _ in history), default=0)
    refs = ", ".join(f"https://github.com/{repo}/issues/{n}" for n in sorted(blockers))
    if count >= 2:
        _update_unblock_reports(repo, issue, body,
                                f"Human action needed: two automatic re-queues already used. Blockers: {refs}")
        return
    outcomes = {_blocker_outcome(repo, n) for n in sorted(blockers | native)}
    if "unlanded" in outcomes:
        _update_unblock_reports(repo, issue, body,
                                f"Human action needed: a blocker closed without landing. Blockers: {refs}")
    if outcomes != {"landed"}:
        return
    # Close reports first; if this or the PATCH fails, the source is still
    # held, and the next poll only sees reports that remain open.
    _update_unblock_reports(repo, issue, body)
    ids = ",".join(str(n) for n in sorted(blockers))
    marker = f"<!-- crew-unblock: {count + 1}; {ids} -->"
    remaining = "".join(remaining)
    body = f"## Re-queue notes\n\nBlockers landed: {refs}\n\n{marker}\n\n{remaining}"
    # shortcut: GitHub has no issue compare-and-swap; don't edit the source
    # during reconciliation. Serialize per issue if adding worker replicas.
    _issue_api(repo, f"/{number}", "--method", "PATCH", "-f", "state=open", "-f", f"body={body}",
               *(arg for label in labels if label != STALLED_LABEL for arg in ("-f", f"labels[]={label}")))


def reconcile_blocked_tasks(repo: str) -> None:
    """Reconcile stalled tasks, including closed issues, without dispatching them."""
    pages = _issue_api(repo, f"?state=all&labels={TASK_LABEL},{STALLED_LABEL}&per_page=100", paginate=True)
    for page in pages:
        for issue in page:
            number = issue["number"]
            if not _source_task(issue, number):
                continue
            try:
                _reconcile_blockers(repo, number)
            except (RuntimeError, OSError, ValueError, KeyError, TypeError) as exc:
                logging.getLogger(__name__).warning("could not reconcile blockers for #%s: %s", number, exc)


def task_issue_runnable(repo: str, number: int, task: str) -> bool:
    """Fail closed if a queued issue changed or acquired a blocker."""
    if type(number) is not int or number < 1:
        return False
    issue = _issue_api(repo, f"/{number}")
    body = issue["body"] or ""
    return (_source_task(issue, number) and issue["state"] == "open"
            and task_text(issue["title"], body) == task
            and not _task_on_hold(body, {label["name"] for label in issue["labels"]})
            and all(_blocker_outcome(repo, blocker) == "landed" for blocker in _native_blockers(repo, number)))


def settle_heartbeat_stall(repo: str, number: int, task: str, reason: str, summary: str) -> None:
    """Retry while the source is open; close and tag in one issue update."""
    if not task_issue_runnable(repo, number, task):
        return
    report_stalled(repo, task, summary, reason=reason, issue_number=number)
    issue = _issue_api(repo, f"/{number}")
    labels = {label["name"] for label in issue["labels"]}
    body = issue["body"] or ""
    if (not _source_task(issue, number) or issue["state"] != "open"
            or task_text(issue["title"], body) != task or _task_on_hold(body, labels)):
        return
    ensure_label(repo, STALLED_LABEL, STALLED_LABEL_DESCRIPTION, STALLED_LABEL_COLOR)
    # shortcut: report and source comment can repeat on a failed close;
    # use a settlement marker if retries become noisy. GitHub has no issue CAS.
    comment_on_task_issue(repo, number, f"Stalled: {reason}\n\n{summary}")
    _issue_api(repo, f"/{number}", "--method", "PATCH", "-f", "state=closed",
               "-f", "state_reason=not_planned",
               *(arg for label in sorted(labels | {STALLED_LABEL}) for arg in ("-f", f"labels[]={label}")))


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
    elif reason in ("heartbeat_timeout", "heartbeat_invalid"):
        why = "No attempt started. To rearm the watch, use a new issue or change the directive."
    elif reason in ("pr_blocked", "task_cost_limit", "task_time_limit", "crew_stop"):
        why = "Delivery did not finish. Check the PR status above before merging or closing it on GitHub."
    elif reason == "no_review":
        why = (
            "No fresh matching review was recorded, so nothing "
            "shipped and this task is not done. It is not retried "
            "automatically. Re-queue it with a refined crew-task issue."
        )
    elif reason == "task_loop_detected":
        why = (
            "The router detected the same failure repeating — the "
            "run was going around the loop instead of making "
            "progress, so it stalled rather than burning to the "
            "caps, and this task is not done. The pattern and "
            "transition history are in the summary above. Re-queue "
            "it with a refined crew-task issue that breaks the loop."
        )
    elif reason == "builder_failed":
        why = (
            "The builder could not deliver a verified PR after the "
            "maximum 3 attempts, so this task is not done and is not "
            "retried automatically. Re-queue it with a refined "
            "crew-task issue."
        )
    elif reason == "review_unavailable":
        why = (
            "The sign-off ledger or current PR could not be verified, so the review status "
            "is unknown and this task is not marked done. Check the ledger "
            "and any PR from this run before re-queuing the task."
        )
    else:
        why = (
            "The run stopped before finishing, so this task "
            "is not done and is not retried automatically. Re-queue it with "
            "a refined crew-task issue (narrower scope)."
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
    "tag_task_stalled", "ask_question",
    "report_stalled", "stalled_issue_payload",
    "task_text", "task_generation", "list_task_issues",
    "default_task_done", "post_default_task_done", "DEFAULT_TASK_MARKER",
    "settled_note_marker", "settlement_note_posted",
    "TASK_LABEL", "STALLED_LABEL",
    "STALLED_LABEL_DESCRIPTION", "STALLED_LABEL_COLOR",
    "STALLED_TITLE_PREFIX",
]
