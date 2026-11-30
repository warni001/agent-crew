"""Crew tools as plain Python functions, exposed to the agents via
agent-framework's ``tool()`` wrapper (see the ``*_TOOLS`` lists below).

GHCR RULE (repo owner, explicit): crew code must NOT attempt a direct
GHCR push with its fine-grained PAT — the PAT has no Packages permission
and a direct push would fail. GHCR push happens only via the GitHub
Actions workflow (GITHUB_TOKEN, packages: write). There is deliberately
no docker-push tool or function in this module; do not add one.

Scope lock: every GitHub function refuses any repo other than
warni001/agent-crew. The shell tool checks command prefixes, rejects
standalone shell operator tokens, and runs argv without a shell.
No tool ever prints or returns a token.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from agent_framework import tool

from .config import ALLOWED_REPO
from .spend import TaskTimeLimitExceeded, remaining_task_seconds

# Default cap for command diagnostics: ~20KB, about 5k tokens.
_MAX_OUTPUT = 20_000
_SHELL_FORBIDDEN = (";", "&&", "||", "|", ">", "<", "`", "$(")
# Builder needs git, tests, and read-only inspection — nothing else.
_SHELL_ALLOWED_PREFIXES = (
    "git ",
    "pytest",
    "python -m pytest",
    "python -m compileall",
    "python -m pip list",
    "ls ",
    "cat ",
    "pwd",
)


def _child_env() -> dict[str, str]:
    """Do not pass the reviewer credential to ordinary child processes."""
    env = os.environ.copy()
    env.pop("REVIEWER_GITHUB_TOKEN", None)
    return env


class _CommandFailed(RuntimeError):
    def __init__(self, message: str, stdout: str):
        super().__init__(message)
        self.stdout = stdout


def _run(
    cmd: list[str],
    timeout: float = 120,
    max_output: int | None = _MAX_OUTPUT,
    *,
    raw_stdout: bool = False,
    review_token: str = "",
    env: dict[str, str] | None = None,
) -> str:
    """Run a command (no shell), raise on failure.

    Never pass secrets in `cmd` and never log the environment: `gh`
    reads GH_TOKEN from the environment itself. By default return
    stripped stdout and stderr, bounded by `max_output`. For file
    reads, `raw_stdout` returns stdout without stripping or truncating.

    The run is binary only for raw reads: text mode (`text=True`)
    normalizes CRLF and lone CR to LF, so a raw read would silently
    lose the file's real line endings. Ordinary commands keep text
    mode, so their diagnostics behave exactly as before. Raw bytes
    are decoded by hand below.
    """
    remaining_task_seconds()  # Don't start a child for an expired task.
    env = _child_env() if env is None else env.copy()
    if review_token:
        env["GH_TOKEN"] = review_token
        env["GH_HOST"] = "github.com"
        env["GH_PROMPT_DISABLED"] = "1"
        for key in ("GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
                    "GH_DEBUG", "DEBUG"):
            env.pop(key, None)
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=not raw_stdout, start_new_session=True, env=env,
    )
    try:
        # Process creation itself is not interruptible. Recheck before waiting.
        remaining = remaining_task_seconds()
        task_bounded = remaining is not None and remaining <= timeout
        try:
            stdout, stderr = proc.communicate(timeout=remaining if task_bounded else timeout)
        except subprocess.TimeoutExpired:
            if task_bounded:
                raise TaskTimeLimitExceeded() from None
            message = f"command timed out after {timeout}s: {cmd[0]}"
            logging.getLogger("crew.tools").warning("command failed: %s", message)
            raise RuntimeError(message) from None
    except BaseException:
        # Kill the group even if its leader exited: its descendants may
        # still hold the pipes. Never wait for EOF again after a timeout.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        finally:
            proc.stdout.close()
            proc.stderr.close()
            try:
                proc.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                logging.getLogger("crew.tools").warning("could not reap %s promptly", cmd[0])
        raise
    remaining_task_seconds()
    if review_token:
        # Never log or return subprocess output from the credentialed review.
        stdout = stderr = ""
    if proc.returncode != 0:
        out = _decode(stdout + stderr).strip()
        # Log the failure here, with the command and its output: the
        # framework catches this exception and hands the model a
        # generic "Error: Function failed." (unless detailed errors
        # are on), so without this log the container shows only an
        # opaque RuntimeError — the Nov 20 #9 run stalled on two of
        # those and nobody could see what the commands even were.
        message = (
            f"{' '.join(cmd[:3])} failed (exit {proc.returncode}): "
            f"{out[:_MAX_OUTPUT]}"
        )
        logging.getLogger("crew.tools").warning("command failed: %s", message)
        raise _CommandFailed(message, _decode(stdout))
    if raw_stdout:
        return _decode(stdout)
    out = _decode(stdout + stderr).strip()
    return out if max_output is None else out[:max_output]


def _decode(data: bytes | str) -> str:
    """Decode subprocess output without newline translation.

    `surrogateescape` keeps non-UTF-8 bytes round-trippable instead
    of raising on a binary file. A str passes through unchanged
    (ordinary commands use text mode).
    """
    if isinstance(data, str):
        return data
    return data.decode("utf-8", errors="surrogateescape")


ALLOWED_REPOS = frozenset({ALLOWED_REPO})
# The image repository, with no tag: tags are always built per commit
# by image_for_commit below. `:latest` is never used — not for deploys
# and not for verification (a `:latest` pull can resolve stale).
GHCR_IMAGE = "ghcr.io/warni001/agent-crew"


def image_for_commit(sha: str) -> str:
    """The image tag to deploy for a commit: an immutable sha tag.

    Never deploy `:latest`: updating with an unchanged `:latest` string
    mints no new Container Apps revision, and a `:latest` pull can
    resolve to a stale cached manifest. A sha tag can only ever point
    at one digest, so both problems go away. Pair it with a unique
    `--revision-suffix` on the update.
    """
    sha = sha.strip()
    if not sha:
        raise ValueError("commit sha must not be empty")
    return f"{GHCR_IMAGE}:sha-{sha}"


def _check_repo(repo: str) -> None:
    if repo != ALLOWED_REPO:
        raise ValueError(
            f"scope lock: crew works only in {ALLOWED_REPO}, not {repo!r}"
        )


def assert_repo_allowed(repo: str) -> None:
    """Public scope-lock check: raise ValueError for any other repo."""
    _check_repo(repo)


def _repo_root() -> Path:
    return Path.cwd().resolve()


def _inside_repo(path: str) -> Path:
    target = (_repo_root() / path).resolve()
    if not target.is_relative_to(_repo_root()):
        raise ValueError(f"refusing path outside the repo checkout: {path!r}")
    return target


# Cap for a single file read: ~100KB of source. Bounds a pathological
# read while covering every file in this repo with room to spare.
_READ_MAX_OUTPUT = 100_000


def read_repo_file(repo: str, path: str, ref: str = "main") -> str:
    """Read a file from the repo at a ref, via the gh CLI (raw content).

    Raw, not base64: the old path decoded `.content`, and `_run`'s
    4000-char cap cut any file over ~3KB mid-string, so b64decode
    failed with 'Incorrect padding' and the crew could not read its
    own larger files (tools.py, roles.py, config.py). A 404 is a
    FileNotFoundError; a directory path is a ValueError.

    The directory check reads the path's type from repository
    metadata, not from the content: a file's content can legitimately
    start with `[` (a JSON array, a bracket-led line), so guessing
    "directory" from the content misreads real files. A directory's
    contents listing is a JSON array, which the jq reports as "dir";
    a file's metadata has type "file".
    """
    _check_repo(repo)
    # The metadata read uses stdout alone: _run's default mixes stderr
    # into the output, so a successful `dir` response accompanied by
    # a stderr warning would fail the `== "dir"` check below.
    try:
        kind = _run(
            [
                "gh", "api", f"repos/{repo}/contents/{path}?ref={ref}",
                "--jq", 'if type == "array" then "dir" else .type end',
            ],
            raw_stdout=True,
        ).strip()
    except RuntimeError as exc:
        if "404" in str(exc):
            raise FileNotFoundError(f"{path!r} not found in {repo}@{ref}") from exc
        raise
    if kind == "dir":
        raise ValueError(f"{path!r} is a directory in {repo}@{ref}, not a file")
    try:
        out = _run(
            ["gh", "api", "-H", "Accept: application/vnd.github.raw",
             f"repos/{repo}/contents/{path}?ref={ref}"],
            raw_stdout=True,
        )
    except RuntimeError as exc:
        if "404" in str(exc):
            raise FileNotFoundError(f"{path!r} not found in {repo}@{ref}") from exc
        raise
    return out


def list_branches(repo: str) -> str:
    """List all branch names in the repo, one per line.

    The planner and builder use this to check whether a branch already
    contains a change before creating a fresh one — a duplicate branch
    is how the Round 4 run rebuilt three changes that already existed
    on round4-merge-signoff, round4-report-opened-pr, and
    round4-readme-status.
    """
    _check_repo(repo)
    # A truncated listing can hide an existing branch and duplicate work.
    return _run(
        ["gh", "api", f"repos/{repo}/branches", "--paginate", "--jq", ".[].name"],
        max_output=None,
    )


def list_open_prs(repo: str, head: str = "") -> str:
    """List open pull requests as JSON (number, title, head branch).

    With `head`, only PRs from that branch. The builder uses this to
    check that no equivalent PR is already open before opening one
    from an existing branch. `gh` is not in run_shell's allowlist,
    so this check cannot be done with run_shell — it needs a tool.
    """
    _check_repo(repo)
    cmd = [
        "gh", "pr", "list", "--repo", repo, "--state", "open",
        "--json", "number,title,headRefName",
    ]
    if head:
        cmd += ["--head", head]
    return _run(cmd)


def list_repo_files() -> str:
    """List the repo-relative tracked files in the local checkout, one per line.

    The planner calls this before planning and declares Files: only
    from this listing, so it never invents a path that does not
    exist. Tracked files only — that is the codebase's own
    convention for what counts as existing (see _runtime_excludes,
    which lists tracked files the same way with `git ls-files`).
    """
    return _run(["git", "ls-files"], raw_stdout=True)


def task_branch_name(issue_number: int | None, task: str) -> str:
    """Deterministic branch for a task: `crew/task-<issue>` for an
    issue task, else `crew/task-<hash>` from the task text, so a
    re-queued task reuses its branch and a retry continues its work."""
    if issue_number is not None:
        return f"crew/task-{int(issue_number)}"
    return f"crew/task-{hashlib.sha1(task.encode('utf-8')).hexdigest()[:8]}"


_BRANCH_RE = re.compile(r"^crew/task-[A-Za-z0-9][A-Za-z0-9._-]*$")


_RUNTIME_PATTERNS = (".env", ".env.*", "*.local")


def _runtime_excludes(ledger_path: str, refs: set[str]) -> list[str]:
    """Protect local runtime data before any command that can discard files."""
    root = _repo_root()
    protected = {Path("crew-ledger.jsonl")}
    for value in (ledger_path, os.environ.get("CREW_LEDGER_PATH", ledger_path)):
        path = Path(os.path.abspath(value))
        # Protect both a ledger symlink (or symlinked parent) and its target.
        for candidate in (path, Path(value).resolve(), *(p for p in path.parents if p.is_symlink())):
            if candidate.is_relative_to(root):
                protected.add(candidate.relative_to(root))

    def is_runtime(path: Path) -> bool:
        return any(
            part != ".env.example" and fnmatchcase(part, pattern)
            for part in path.parts for pattern in _RUNTIME_PATTERNS
        )

    tracked = set(_run(["git", "ls-files", "-z"], raw_stdout=True).split("\0"))
    for ref in sorted(refs):
        tracked.update(_run(
            ["git", "ls-tree", "-rz", "--name-only", ref], raw_stdout=True,
        ).split("\0"))
    for name in sorted(tracked - {""}):
        path = Path(name)
        overlaps_ledger = any(
            path.is_relative_to(p) or p.is_relative_to(path) for p in protected
        )
        # A tracked file can replace an untracked directory at that path.
        contains_runtime = path.is_dir() and any(
            is_runtime(p.relative_to(root)) for p in (root / path).rglob("*")
        )
        if is_runtime(path) or overlaps_ledger or contains_runtime:
            raise RuntimeError(f"tracked path conflicts with protected runtime data: {name}")

    # Use literal, root-anchored ignore rules for configured ledger paths.
    patterns = [*_RUNTIME_PATTERNS, "!.env.example"]
    for path in sorted(protected):
        name = path.as_posix()
        if "\n" in name or "\r" in name or name == ".":
            raise ValueError(f"cannot protect ledger path {name!r}")
        patterns.append("/" + re.sub(r"([\\*?\[\] ])", r"\\\1", name))
    exclude = Path(_run(["git", "rev-parse", "--git-path", "info/exclude"]))
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_bytes() if exclude.exists() else b""
    missing = [os.fsencode(pattern) for pattern in patterns
               if os.fsencode(pattern) not in existing.splitlines()]
    if missing:
        with exclude.open("ab") as stream:
            stream.write(b"\n" + b"\n".join(missing) + b"\n")
    return patterns


def _require_clean_checkout(branch: str) -> None:
    status = _run(["git", "status", "--short", "--untracked-files=all"], raw_stdout=True)
    if status.strip():
        raise RuntimeError(f"workspace still dirty on {branch}:\n{status.rstrip()}")


def ensure_task_branch(branch: str, ledger_path: str = "crew-ledger.jsonl") -> str:
    """Reset the disposable checkout to fresh main, then resume or create the task branch."""
    if not _BRANCH_RE.fullmatch(branch):
        raise ValueError(f"refusing unexpected branch name: {branch!r}")
    main = "refs/remotes/origin/main"
    _run(["git", "fetch", "origin", f"+refs/heads/main:{main}"])
    local = f"refs/heads/{branch}"
    remote = f"refs/remotes/origin/{branch}"
    if local in _run(["git", "for-each-ref", "--format=%(refname)", local]).splitlines():
        target = local
        checkout = [branch]
    elif _run(["git", "ls-remote", "--heads", "origin", local], raw_stdout=True).strip():
        _run(["git", "fetch", "origin", f"+{local}:{remote}"])
        target = remote
        checkout = ["-b", branch, "--track", remote]
    else:
        target = main
        checkout = ["-b", branch, main]

    patterns = _runtime_excludes(ledger_path, {"HEAD", main, target})
    _run(["git", "reset", "--hard", "HEAD"])
    _run(["git", "clean", "-fd", *(f"-e{pattern}" for pattern in patterns)])
    _run(["git", "checkout", "--no-overwrite-ignore", "-B", "main", main])
    _require_clean_checkout("main")
    _run(["git", "checkout", "--no-overwrite-ignore", *checkout])
    _require_clean_checkout(branch)
    return branch


def pr_checks(repo: str, pr_number: int) -> str:
    """Report the PR head, mergeability, and CI checks with diagnostic URLs."""
    pr = _pr_view(repo, pr_number, "headRefOid,mergeable,statusCheckRollup")
    return json.dumps({
        "head": pr["headRefOid"], "mergeable": pr["mergeable"],
        "checks": [_check_status(check) for check in pr["statusCheckRollup"] or []],
    })


def _pr_view(repo: str, pr_number: int, fields: str) -> dict:
    _check_repo(repo)
    if type(pr_number) is not int or pr_number <= 0:
        raise ValueError("expected a positive integer PR number")
    return json.loads(_run([
        "gh", "pr", "view", str(pr_number), "--repo", repo, "--json", fields,
    ], raw_stdout=True))


def _valid_sha(sha: object) -> bool:
    return isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}", sha) is not None


@dataclass(frozen=True)
class TaskPR:
    branch: str
    number: int
    head: str

    def verify(self, repo: str, *, allow_merged: bool = False) -> None:
        pr = _pr_view(repo, self.number, "headRefOid,headRefName,baseRefName,state,isCrossRepository")
        if (not _valid_sha(self.head) or pr["headRefOid"] != self.head
                or pr["headRefName"] != self.branch or pr["baseRefName"] != "main"
                or pr["isCrossRepository"] is not False
                or pr["state"] not in ({"OPEN", "MERGED"} if allow_merged else {"OPEN"})):
            raise RuntimeError(f"PR #{self.number} does not match the pushed task commit on {self.branch}.")


@dataclass
class _ReviewContext:
    issue_number: int | None
    target: TaskPR
    diff_read: bool = False


_review_context: ContextVar[_ReviewContext | None] = ContextVar("review_context", default=None)


def read_pr(repo: str, pr_number: int) -> str:
    """Read a PR's title and description and its diff at a pinned head SHA."""
    review = _review_context.get()
    if review is not None and pr_number != review.target.number:
        raise RuntimeError("read_pr requires the verified task PR")
    pr = _pr_view(repo, pr_number, "title,body,baseRefOid,headRefOid")
    base, head = pr["baseRefOid"], pr["headRefOid"]
    if review is not None and head != review.target.head:
        raise RuntimeError("PR head moved; stop and report it")
    if not (_valid_sha(base) and _valid_sha(head)):
        raise RuntimeError("GitHub did not return valid PR commit IDs")
    diff = _run([
        "gh", "api", "--hostname", "github.com", "-H", "Accept: application/vnd.github.diff",
        f"repos/{repo}/compare/{base}...{head}",
    ], raw_stdout=True)
    if len(diff) > _READ_MAX_OUTPUT:
        raise RuntimeError("PR diff is too large to review with read_pr")
    result = f"Head SHA: {head}\nTitle: {pr['title']}\n\n{pr['body'] or ''}\n\nDiff:\n{diff}"
    if review is not None:
        # Tool calls may run in separate asyncio tasks sharing this context value.
        review.diff_read = True
    return result


def _require_pr_footer(body: str) -> None:
    """Refuse a PR body that does not end with the Ponytail footer.

    The description must end with the skipped/not-checked/risk note
    (ponytail.md): the last three non-empty lines start with
    "Skipped:", "Not checked:", "Risk:" in that order. A missing footer
    used to reach the reviewer as a changes_requested; catching it here
    lets the builder add it and retry instead of stalling the PR.
    """
    lines = [line.strip() for line in body.strip().splitlines() if line.strip()]
    tail = lines[-3:]
    expected = ("Skipped:", "Not checked:", "Risk:")
    if len(tail) < 3 or any(
        not line.startswith(prefix) for line, prefix in zip(tail, expected)
    ):
        raise ValueError(
            "PR body must end with the skipped/not-checked/risk note "
            "(Skipped: / Not checked: / Risk:) — add it and retry"
        )


def open_pr(
    repo: str, title: str, body: str, head: str, base: str = "main", draft: bool = True,
) -> str:
    """Open a draft pull request by default. Returns the PR URL. Call only after tests pass."""
    _check_repo(repo)
    _require_pr_footer(body)
    cmd = ["gh", "pr", "create", "--repo", repo, "--head", head,
           "--base", base, "--title", title, "--body", body]
    if draft:
        cmd.append("--draft")
    return _run(cmd)


def comment_on_pr(repo: str, pr_number: int, body: str) -> str:
    """Comment on a pull request."""
    _check_repo(repo)
    return _run(
        ["gh", "pr", "comment", str(pr_number), "--repo", repo, "--body", body]
    )


@contextmanager
def review_task_issue(issue_number: int | None, target: TaskPR):
    """Bind formal review and its diff read to one workflow review attempt."""
    if issue_number is not None and (type(issue_number) is not int or issue_number < 1):
        raise ValueError("issue number must be a positive integer")
    token = _review_context.set(_ReviewContext(issue_number, target))
    try:
        yield
    finally:
        _review_context.reset(token)


def record_sign_off(pr_number: int, verdict: str, head_sha: str, notes: str = "") -> str:
    """Post a formal GitHub review for the exact head SHA returned by read_pr.

    Verdict is 'approved' or 'changes_requested'. Requires the dedicated
    REVIEWER_GITHUB_TOKEN; never uses the crew token to post a review.
    After recording approval, mark an open draft at the approved head ready.
    """
    if type(pr_number) is not int or pr_number <= 0:
        raise ValueError("expected a positive integer PR number")
    if verdict not in ("approved", "changes_requested"):
        raise ValueError(f"verdict must be 'approved' or 'changes_requested', got {verdict!r}")
    if not _valid_sha(head_sha):
        raise ValueError("expected a full reviewed head SHA from read_pr")
    token = os.environ.get("REVIEWER_GITHUB_TOKEN", "").strip()
    if not token:
        message = "missing REVIEWER_GITHUB_TOKEN: cannot post a formal GitHub review"
        logging.getLogger("crew.tools").warning(message)
        raise RuntimeError(message)
    review = _review_context.get()
    issue_number = review.issue_number if review is not None else None
    if review is not None:
        target = review.target
        if (pr_number, head_sha) != (target.number, target.head):
            raise RuntimeError("review requires the verified task PR and head")
        if not review.diff_read:
            raise RuntimeError("complete read_pr for the verified task PR and head before signing off")
        target.verify(ALLOWED_REPO)
    elif _pr_view(ALLOWED_REPO, pr_number, "headRefOid")["headRefOid"] != head_sha:
        raise RuntimeError("PR head moved since the diff was read; review the new head")

    from .ledger import review_ledger

    # The explicit commit_id also handles a push between the read and POST.
    _run([
        "gh", "api", "--hostname", "github.com", "--method", "POST",
        f"repos/{ALLOWED_REPO}/pulls/{pr_number}/reviews",
        "-f", f"commit_id={head_sha}",
        "-f", "event=" + ("APPROVE" if verdict == "approved" else "REQUEST_CHANGES"),
        "-f", f"body={notes if notes.strip() else verdict}",
    ], review_token=token)
    entry = review_ledger().record(
        "review_sign_off", pr_number=pr_number, verdict=verdict, head_sha=head_sha, notes=notes,
        **({"issue_number": issue_number} if issue_number is not None else {}),
    )
    result = f"posted GitHub review and recorded {verdict} for PR #{pr_number} at {entry['ts']}"
    if verdict == "approved":
        pr = _pr_view(ALLOWED_REPO, pr_number, "headRefOid,state,isDraft")
        if pr["state"] == "OPEN" and pr["isDraft"]:
            if pr["headRefOid"] != head_sha:
                return f"{result}; not marked ready because the head moved; review the new head"
            # shortcut: ready has no expected-head argument; use a server-side
            # pin if GitHub adds one. Shipping still requires the approved head.
            _run(["gh", "pr", "ready", str(pr_number), "--repo", ALLOWED_REPO])
            result += "; marked ready for review"
    return result


def _approved_head(pr_number: int) -> str:
    from .ledger import review_ledger

    if type(pr_number) is not int or pr_number <= 0:
        raise RuntimeError("expected a positive integer PR number")
    try:
        sign_offs = review_ledger().sign_offs(pr_number)
    except (OSError, ValueError, AttributeError) as exc:
        raise RuntimeError("reviewer sign-off ledger is unreadable") from exc
    if not sign_offs:
        raise RuntimeError("no reviewer sign-off recorded")
    if sign_offs[-1].get("verdict") != "approved":
        raise RuntimeError("latest reviewer sign-off is not approved")
    head = sign_offs[-1].get("head_sha")
    if not _valid_sha(head):
        raise RuntimeError("latest approval has no valid head SHA; review the PR again")
    return head


def check_review_sign_off(pr_number: int) -> str:
    """Report the latest ledger sign-off for this PR, without checking its live head."""
    try:
        head = _approved_head(pr_number)
    except RuntimeError as exc:
        return f"NO: PR #{pr_number}: {exc}."
    return f"YES: PR #{pr_number} has an approved latest reviewer sign-off for {head}."


class AutoMergeAlreadyEligible(RuntimeError):
    """GitHub rejected enabling auto-merge because the PR can already merge."""


def _auto_merge(repo: str, pr_id: str, head: str | None = None) -> None:
    _check_repo(repo)
    # gh pr merge --auto can choose a direct merge for an immediately
    # mergeable PR. Call the enable-only mutation instead, with a server-side pin.
    if head is None:
        operation = "disablePullRequestAutoMerge"
        declaration, fields, args = "", "", []
    else:
        operation = "enablePullRequestAutoMerge"
        declaration = ", $head: GitObjectID!"
        fields = ", expectedHeadOid: $head, mergeMethod: MERGE"
        args = ["-f", f"head={head}"]
    try:
        _run([
            "gh", "api", "graphql", "--hostname", "github.com", "-f",
            f"query=mutation($id: ID!{declaration}) {{ {operation}(input: "
            f"{{pullRequestId: $id{fields}}}) {{ clientMutationId }} }}",
            "-f", f"id={pr_id}", *args,
        ], raw_stdout=True)
    except _CommandFailed as exc:
        if head is not None:
            try:
                response = json.loads(exc.stdout)
            except ValueError:
                response = None
            errors = response.get("errors") if isinstance(response, dict) else None
            # shortcut: GitHub gives this rejection no dedicated code; update
            # the exact message match if GitHub changes its GraphQL diagnostic.
            if (isinstance(errors, list) and len(errors) == 1 and isinstance(errors[0], dict)
                    and errors[0].get("path") == [operation]
                    and errors[0].get("message") == "Pull request is in clean status"):
                raise AutoMergeAlreadyEligible(errors[0]["message"]) from exc
        raise


def _armable_pr(repo: str, pr_number: int, head: str) -> dict:
    pr = _pr_view(repo, pr_number, "id,headRefOid,state,baseRefName,isCrossRepository,isDraft,"
                  "autoMergeRequest,mergeable,statusCheckRollup")
    if pr["headRefOid"] != head:
        raise RuntimeError("PR head moved since approval; review the new head")
    if pr["state"] != "OPEN" or pr["baseRefName"] != "main" or pr["isCrossRepository"] or pr["isDraft"]:
        raise RuntimeError("auto-merge requires an open, non-draft PR to main from this repo")
    if pr["autoMergeRequest"] is not None:
        raise RuntimeError("auto-merge is already enabled; refusing to take over another request")
    return pr


def merge_pr(repo: str, pr_number: int, head: str) -> str:
    """Arm auto-merge for a ship request; return the PR node ID, never merge directly."""
    _check_repo(repo)
    if _approved_head(pr_number) != head:
        raise RuntimeError("latest approval is not for the requested head")
    pr = _armable_pr(repo, pr_number, head)
    blockers, waiting = _pr_check_state(pr)
    if blockers or waiting:
        raise RuntimeError("cannot arm auto-merge: " + "; ".join(blockers + waiting))
    _auto_merge(repo, pr["id"], head)
    return pr["id"]


_SEVERITY = re.compile(
    r"\b(?:critical|high)[ -](?:severity|priority|risk|impact)\b|"
    r"\bseverity\s*:\s*(?:critical|high)\b|"
    r"^\s*(?:[-#*]+\s*)?(?:critical|high)\*{0,2}\s*[:—-]",
    re.IGNORECASE | re.MULTILINE,
)
_FAILED_CHECKS = {"FAILURE", "ERROR", "CANCELLED", "TIMED_OUT", "ACTION_REQUIRED", "STARTUP_FAILURE", "STALE"}
_PASSED_CHECKS = {"SUCCESS", "SKIPPED", "NEUTRAL"}


def _check_status(check: dict) -> dict:
    return {
        "name": check.get("name") or check.get("context") or "unnamed check",
        "status": check.get("status"),
        "conclusion": check.get("conclusion"),
        "state": check.get("state"),
        "url": check.get("detailsUrl") or check.get("targetUrl") or "",
    }


def _pr_check_state(pr: dict) -> tuple[list[str], list[str]]:
    """Separate actionable failures from checks that are not green yet."""
    blockers, waiting = [], []
    if pr["mergeable"] == "CONFLICTING":
        blockers.append("Merge conflict with main")
    elif pr["mergeable"] != "MERGEABLE":
        waiting.append("GitHub has not confirmed mergeability")
    checks = pr["statusCheckRollup"] or []
    if not checks:
        waiting.append("No CI checks reported yet")
    for raw in checks:
        check = _check_status(raw)
        outcome = check["conclusion"] or check["state"]
        label = f"{check['name']} {check['url']}".rstrip()
        if outcome in _FAILED_CHECKS:
            blockers.append(f"CI {outcome}: {label}")
        elif outcome not in _PASSED_CHECKS or check["status"] not in (None, "COMPLETED"):
            waiting.append(f"CI {check['status'] or outcome or 'pending'}: {label}")
    return blockers, waiting


def _ship_findings(repo: str, pr_number: int, pr: dict) -> list[str]:
    findings, _ = _pr_check_state(pr)
    # shortcut: severity is text-based; use required bot checks when findings
    # must block merge. gh pr view omits inline review comments. Read all three
    # REST collections and use GitHub's account type, not a display name.
    for endpoint in (f"pulls/{pr_number}/reviews", f"pulls/{pr_number}/comments",
                     f"issues/{pr_number}/comments"):
        pages = json.loads(_run([
            "gh", "api", "--hostname", "github.com", f"repos/{repo}/{endpoint}",
            "--paginate", "--slurp",
        ], raw_stdout=True))
        for page in pages:
            for item in page:
                body = item.get("body") or ""
                if ((item.get("user") or {}).get("type") == "Bot"
                        and item.get("state") != "DISMISSED"
                        and item.get("commit_id", pr["headRefOid"]) == pr["headRefOid"]
                        and _SEVERITY.search(body)):
                    findings.append(f"Review bot: {item.get('html_url', '')}\n{body}")
    return findings


def read_file(path: str) -> str:
    """Read a file from the local checkout (must stay inside the repo)."""
    return _inside_repo(path).read_text(encoding="utf-8")


def write_file(path: str, content: str) -> str:
    """Write a file in the local checkout (must stay inside the repo)."""
    target = _inside_repo(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"wrote {path} ({len(content)} bytes)"


# The builder and its tool calls can run in separate asyncio tasks.
# Share the set by reference, and bind it only during the builder attempt.
_pytest_failures: ContextVar[set[str] | None] = ContextVar("pytest_failures", default=None)

# shortcut: tracks the default pytest short summary, not custom reporters or
# suppressed summaries; use structured pytest reports if those are needed.
_PYTEST_NODE = re.compile(r"^(?:FAILED|ERROR) ([^\s\[]+(?:\[[^\n]*?\])?)(?: - .*)?$", re.MULTILINE)


def _run_offline_pytest(cmd: list[str], *, full_suite: bool) -> str:
    """Contain accidental gh calls from pytest and its descendants."""
    # shortcut: this catches accidental gh use, not arbitrary network
    # access; use OS isolation before running untrusted tests.
    with tempfile.TemporaryDirectory(prefix="crew-pytest-") as directory:
        root = Path(directory).resolve()
        config = root / "config"
        config.mkdir()
        attempted = root / "gh-attempted"
        stub = root / "gh"
        stub.write_text(
            f"#!/bin/sh\n: > {shlex.quote(str(attempted))}\n"
            "echo 'gh is disabled in offline crew tests' >&2\nexit 1\n",
            encoding="utf-8",
        )
        stub.chmod(0o700)
        env = _child_env()
        for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"):
            env.pop(key, None)
        env["GH_CONFIG_DIR"] = str(config)
        env["GH_PROMPT_DISABLED"] = "1"
        env["PATH"] = str(root) + os.pathsep + env.get("PATH", os.defpath)
        try:
            result = _run(cmd, timeout=300, env=env)
        except _CommandFailed as exc:
            failures = _pytest_failures.get()
            if failures is not None:
                output = re.sub(r"\x1b\[[0-9;]*m", "", exc.stdout)
                summary = output.rpartition(" short test summary info ")[2]
                nodes = _PYTEST_NODE.findall(summary)
                if full_suite and nodes:
                    failures.clear()
                failures.update(nodes)
            if attempted.exists():
                raise RuntimeError("pytest attempted to launch gh; mock GitHub calls in offline tests") from exc
            raise
        if attempted.exists():
            raise RuntimeError("pytest attempted to launch gh; mock GitHub calls in offline tests")
        if full_suite and (failures := _pytest_failures.get()) is not None:
            failures.clear()
        return result


def run_pytest(extra_args: str = "") -> str:
    """Run the repo test suite. Returns pytest output; raises on failure."""
    args = shlex.split(extra_args)
    return _run_offline_pytest([sys.executable, "-m", "pytest", "-q", *args],
                               full_suite=args in ([], ["-q"]))


def run_shell(command: str) -> str:
    """Run one allowlisted shell command (git, pytest, compileall, ls, cat).

    Rejects standalone shell operator tokens. Metacharacters embedded in
    quoted arguments are passed as data; no shell interprets them.
    Refusals are logged, not just raised: a refusal is a failed tool
    call too, and the framework's log line for it carries no detail.
    """
    cmd = shlex.split(command)
    if any(tok in _SHELL_FORBIDDEN for tok in cmd):
        logging.getLogger("crew.tools").warning(
            "run_shell refused command with shell metacharacters: %r", command
        )
        raise ValueError(f"refusing command with shell metacharacters: {command!r}")
    if not command.startswith(_SHELL_ALLOWED_PREFIXES):
        logging.getLogger("crew.tools").warning(
            "run_shell refused command outside the allowlist: %r", command
        )
        raise ValueError(
            "refusing command outside the allowlist "
            f"(git/pytest/compileall/ls/cat/pwd): {command!r}"
        )
    if cmd[0] == "pytest" or cmd[:3] == ["python", "-m", "pytest"]:
        args = cmd[1:] if cmd[0] == "pytest" else cmd[3:]
        return _run_offline_pytest(cmd, full_suite=args in ([], ["-q"]))
    return _run(cmd, timeout=300)


# Framework wrappers. Plain functions above stay directly callable (and
# testable without the framework); these are what the agents receive.
# NOTE: there is deliberately no check_credit tool. Credit is enforced
# in code by the loop (orchestration.run_task refuses to start a task
# past the budget/deadline) — the agents must never check it themselves:
# the instruction to check before acting looped forever, each check
# re-sending full history as prompt tokens, and repeated checks
# preceded a 400 about a missing tool call.
READ_TOOLS = [tool(f) for f in (
    read_repo_file, read_file, list_branches, list_open_prs, list_repo_files,
)]
BUILD_TOOLS = [tool(f) for f in (
    read_repo_file, read_file, write_file, run_pytest, run_shell,
    open_pr, comment_on_pr, list_branches, list_open_prs, pr_checks,
)]
REVIEW_TOOLS = [tool(f) for f in (
    read_repo_file, read_file, comment_on_pr, record_sign_off, pr_checks,
    read_pr, list_open_prs, check_review_sign_off,
)]
MERGE_TOOLS = [tool(f) for f in (
    comment_on_pr, check_review_sign_off, pr_checks,
)]
ALL_TOOLS = [tool(f) for f in (
    read_repo_file, open_pr, comment_on_pr,
    read_file, write_file, run_pytest, run_shell,
    record_sign_off, check_review_sign_off,
    list_branches, list_open_prs, list_repo_files, pr_checks, read_pr,
)]

__all__ = [
    "read_repo_file", "open_pr", "comment_on_pr", "merge_pr",
    "read_file", "write_file", "run_pytest", "run_shell",
    "record_sign_off", "check_review_sign_off",
    "list_branches", "list_open_prs", "list_repo_files", "pr_checks", "read_pr",
    "task_branch_name", "ensure_task_branch",
    "ALLOWED_REPOS", "GHCR_IMAGE", "image_for_commit", "assert_repo_allowed",
    "READ_TOOLS", "BUILD_TOOLS", "REVIEW_TOOLS", "MERGE_TOOLS", "ALL_TOOLS",
]
