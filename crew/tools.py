"""Crew tools as plain Python functions, exposed to the agents via
agent-framework's ``tool()`` wrapper (see the ``*_TOOLS`` lists below).

GHCR RULE (repo owner, explicit): crew code must NOT attempt a direct
GHCR push with its fine-grained PAT — the PAT has no Packages permission
and a direct push would fail. GHCR push happens only via the GitHub
Actions workflow (GITHUB_TOKEN, packages: write). There is deliberately
no docker-push tool or function in this module; do not add one.

Scope lock: every GitHub function refuses any repo other than
warni001/agent-crew. The builder's shell is the framework's
LocalShellTool (agent-framework-tools) with a ShellPolicy carrying
the allowlist; a quoting-aware scan refuses shell operators outside
quotes, and `git apply` is denied outright. The builder
edits files only with the edit tool (view/create/str_replace/insert),
never a whole-file write back. No tool ever prints or returns a token.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path

from agent_framework import tool
from agent_framework_tools.shell import (
    LocalShellTool,
    ShellDecision,
    ShellPolicy,
    ShellRequest,
)

from .codes import FailureSignature
from .config import ALLOWED_REPO
from .spend import TaskTimeLimitExceeded, remaining_task_seconds

# Default cap for command diagnostics: ~20KB, about 5k tokens.
_MAX_OUTPUT = 20_000
# Builder shell policy (framework LocalShellTool + ShellPolicy, see
# build_builder_shell_policy): the allowlist is regexes searched
# against the stripped command, so each pattern is anchored at the
# start to keep the old prefix semantics. pytest is deliberately NOT
# here: the framework session cannot strip tokens or stub `gh` per
# command, so a test run through the shell would lose the offline
# containment (see _run_offline_pytest); the builder runs tests only
# through run_pytest, which keeps it.
#
# The allowlist is deliberately broad for safe, read-only diagnostics
# (John, Dec 4): one-off additions kept failing the canary — `id` for
# the non-root probe, then the env-presence probe — so allow the
# read-only commands a builder might reasonably need rather than
# whack-a-moleing each one. The boundary is read-only: nothing here
# writes, executes arbitrary code, or prints a secret value. `echo`
# stays out (it builds payloads); `env`/`printenv` stay out (they print
# values). `python -c` is the general one-liner form below (Dec 5,
# #297). It replaces the env-presence idioms (`in os.environ`,
# `os.environ.get(...) is not None`, `os.getenv(...) is not None`,
# each in a var-name and a `checkN` label form), which were a brittle
# exact-match gate — the seventh canary failed on a
# semantically-equivalent form the policy denied. A general one-liner
# adds no capability the builder does not already have: it writes
# Python code and executes it (tests at least), so it can already
# spawn a process or read a value via a file. The one-liner just
# makes testing easier. The denylist still blocks credential files,
# so the floor stands. `python3` is accepted alongside `python`.
#
# Dec 5 allowlist audit (hand PR): two gaps the #270 LiteLLM task
# exposed. (1) `pip install`: only `pip list` was allowed, so ANY
# install failed — the builder could never take the maintained-library
# rung (ponytail) or follow "prefer a maintained library over
# hand-rolled plumbing". run_pytest runs in the worker's Python env, so
# a new dep must actually be installed to be importable/testable;
# --dry-run alone cannot do that. The sandbox is ephemeral, runs as
# non-root appuser, and holds no secrets except its own repo-scoped
# token, so an install inside it does not persist and does not affect
# anything outside. The entry is the `install` subcommand only (not a
# blanket `pip`): uninstall/config/cache stay denied. The sandbox runs
# as appuser and system site-packages is root-owned, so installs must
# use --user — a bare install fails with PermissionError and pip's error
# suggests --user, so the builder self-corrects (the builder skill
# says so). (2) `curl` GET: the builder could not fetch a public API
# (the Retail Prices catalog for the costing-table refresh). The form
# allowed is GET-only, https-only, stdout-only, with a small safe flag
# set (-f/-s/-S/-L, --fail/--silent/--show-error/--location,
# --max-time); it blocks -X/-d/-H/-u/-o (method, data, auth headers,
# file writes), -k/--insecure (TLS verification stays on), and non-https
# URLs. No secrets are in the shell env (clean_env + dropped token
# vars), so a GET cannot exfiltrate a credential, and the response is
# capped at ~20KB by the shell. A custom package index is blocked in
# the denylist below (installing from an attacker-controlled index is
# the supply-chain vector; the default PyPI index is the only source).
#
# Dec 5 allowlist widening (#297): `grep`/`rg` (read-only search — a
# basic need when investigating a failure; `git grep` is a workaround,
# not an obvious one) and `npm install`/`node`. The shell policy is a
# guardrail, not a security boundary: the builder already writes and
# executes Python, so it can reach the shell anyway. The framework calls it
# "a UX pre-filter, not a security boundary". Gating basic
# diagnostic needs behind it buys no security — it only creates
# stalls (the #289 loop, where the builder was denied while
# investigating a file it had already edited).
# shortcut: accept literal shell words only; use argv-based execution if
# script filenames must include spaces or shell metacharacters.
# The framework compiles string patterns case-insensitively by default.
_SCRIPT_PATH = r"(?:\./)?scripts/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+"
_PYTHON_SCRIPT = rf"^(?-i:python3?[ \t]+(?P<path>{_SCRIPT_PATH}\.py))(?=[ \t]|\Z)"
_DIRECT_SCRIPT = rf"^(?-i:(?P<path>{_SCRIPT_PATH}))(?=[ \t]|\Z)"
_SHELL_POLICY_ALLOWLIST = (
    _PYTHON_SCRIPT,
    _DIRECT_SCRIPT,
    r"^git ",
    r"^python -m compileall",
    r"^python -m pip list",
    r"^python -m pip install",
    # Dec 6 allowlist widening (#327): package version queries — the
    # builder could install a package but not ask what versions exist
    # (#318). Read-only PyPI queries; the denylist's --index-url floor
    # still applies, so no custom index.
    r"^python -m pip index versions\b",
    r"^python -m pip show\b",
    r"^python -m pip download\b",
    r"^python3? -c ",
    # Dec 6 (#327): package version queries — npm view/list are the
    # read-only counterparts of pip index/show. npm/node were
    # allowlisted in #297; they resolve in the image (nodejs and npm
    # are in the Dockerfile's apt step) and stay.
    r"^npm (install|ci)\b",
    r"^node\b",
    r"^npm view\b",
    r"^npm list\b",
    r"^grep ",
    r"^rg ",
    # Dec 6 (#327): read-only inspection — find, diff, stat, du,
    # checksums, od, file. These are diagnostics; the denylist gains
    # find's destructive forms (-exec, -delete, ...) so find cannot
    # execute or delete. `file` needs the file package in the image
    # (Dockerfile); find/diff need findutils/diffutils.
    r"^find\b",
    r"^diff\b",
    r"^stat\b",
    r"^du\b",
    r"^md5sum\b",
    r"^sha256sum\b",
    r"^od\b",
    r"^file\b",
    # Dec 6 (#327): text processing — the standard toolkit. sort/uniq/
    # awk/cut/tr compose with pipelines (see _builder_shell_decision);
    # sed is -n only (print a range) — in-place edits go through the
    # edit tool, and sed -i is denied below.
    r"^sort\b",
    r"^uniq\b",
    r"^awk\b",
    r"^sed -n\b",
    r"^cut\b",
    r"^tr\b",
    r"^ls ",
    r"^cat ",
    r"^head ",
    r"^tail ",
    r"^wc ",
    r"^pwd",
    r"^id",
    r"^whoami",
    r"^uname",
    r"^which ",
    r"^curl(?: -[fSsL]+| --fail| --silent| --show-error| --location| --max-time [0-9]+)* (?:\"https://[^\"]+\"|https://\S+)$",
)
# Denylist is checked first, so this wins over the allowlist: the
# builder never applies a generated patch (a patch against stale files
# is the failure mode on record — stalls #178 twice, #186, #187, #197,
# #199 — edits go through the edit tool instead), and `pip install`
# never uses a custom package index (Dec 5 audit: installing from an
# attacker-controlled index is the supply-chain vector; the default
# PyPI index is the only source).
_SHELL_POLICY_DENYLIST = (
    r"\bgit\s+apply\b",
    # Dec 11 (#448): a shell `git push` would publish around the
    # tested-tree gate in commit_and_push, which is the publication
    # path. Pushing goes through commit_and_push only.
    r"\bgit\s+push\b",
    r"--(extra-)?index-url\b",
    r"\.ssh/|id_ed25519|id_rsa|\.pem\b|\.env\b",
    # Dec 6 (#327): find must not execute or delete — the -exec /
    # -delete forms turn a read-only locator into an action.
    r"\s-(exec|execdir|ok|delete|fls|fprint)\b",
    # Dec 6 (#327): sed -i edits in place through the shell — edits go
    # through the edit tool. The match stays inside the sed invocation
    # (no crossing | or &) so a later segment's -i flag is not caught.
    # Load-bearing, not dead: `sed -n -i` matches the `sed -n`
    # allowlist entry, so only this entry keeps in-place edits out.
    r"\bsed\b[^|&]*\s-i\b",
    # Dec 6 (#327): the gh token file — readable from the builder shell
    # today (mode 0600, same uid, GH_CONFIG_DIR in the clean env, cat
    # and grep allowlisted). A text filter stops the casual read, not a
    # builder constructing the path in Python; the deeper fix
    # (separating the token from the builder-readable filesystem) is a
    # separate hardening item.
    r"hosts\.yml",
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
    stdin: str | None = None,
    success_codes: tuple[int, ...] = (0,),
) -> str:
    """Run a command (no shell), raise unless its exit code is accepted.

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
    input_options = {} if stdin is None else {
        "input": stdin.encode("utf-8", errors="surrogateescape") if raw_stdout else stdin,
    }
    proc = subprocess.Popen(
        cmd, stdin=subprocess.PIPE if stdin is not None else None,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=not raw_stdout, start_new_session=True, env=env,
    )
    try:
        # Process creation itself is not interruptible. Recheck before waiting.
        remaining = remaining_task_seconds()
        task_bounded = remaining is not None and remaining <= timeout
        try:
            stdout, stderr = proc.communicate(timeout=remaining if task_bounded else timeout, **input_options)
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
            if stdin is not None:
                proc.stdin.close()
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
    if proc.returncode not in success_codes:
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


def _refuse_protected_path(path: str) -> None:
    """Refuse the paths the sandbox worker's execute guard refuses.

    Absolute paths, any `..`, anything under `.github/workflows`,
    and anything inside `.git`. `_inside_repo` already refuses paths
    outside the checkout; this is the additional guard the worker
    applies at its own layer (sandbox_worker.execute) for the file
    mutations — create/edit/insert/delete. delete_file enforces it
    here too, so the guard holds in both layers.
    """
    given = Path(path)
    resolved = _inside_repo(path).relative_to(_repo_root())
    if given.is_absolute() or ".." in given.parts or any(
        p.is_relative_to(".github/workflows") or ".git" in p.parts
        for p in (given, resolved)
    ):
        raise ValueError(f"refusing protected path {path!r}")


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
    # The documented read cap, enforced like git_diff/git_show: an
    # over-cap file truncates with a note, it does not raise (unlike
    # read_pr, whose raise is the review gate's hard stop).
    if len(out) > _READ_MAX_OUTPUT:
        return out[:_READ_MAX_OUTPUT] + f"\n... (truncated to {_READ_MAX_OUTPUT} bytes)"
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
    from an existing branch. `gh` is not in the builder shell
    policy's allowlist, so this check cannot be done with the shell —
    it needs a tool.
    """
    _check_repo(repo)
    cmd = [
        "gh", "pr", "list", "--repo", repo, "--state", "open",
        "--json", "number,title,headRefName",
    ]
    if head:
        cmd += ["--head", head]
    return _run(cmd)


def list_issues(repo: str, label: str = "", state: str = "open", query: str = "") -> str:
    """List issues as JSON (number, title, labels).

    With `label`, only issues carrying it; with `query`, a `gh issue
    list --search` query. The builder uses this to find related work
    before starting a task. `gh` is not in the builder shell policy's
    allowlist, so this check cannot be done with the shell — it needs
    a tool.
    """
    _check_repo(repo)
    if state not in ("open", "closed", "all"):
        raise ValueError(f"issue state must be open, closed, or all, got {state!r}")
    cmd = [
        "gh", "issue", "list", "--repo", repo, "--state", state,
        "--json", "number,title,labels",
    ]
    if label:
        cmd += ["--label", label]
    if query:
        cmd += ["--search", query]
    return _run(cmd)


def list_repo_files() -> str:
    """List the repo-relative tracked files in the local checkout, one per line.

    The planner calls this before planning and uses this listing for
    existing-file targets. New files are declared separately with an
    explicit create entry.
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


_WATCH_STATUS = {"queued", "in_progress", "completed", "waiting", "requested", "pending"}
_WATCH_CONCLUSION = {"success", "failure", "neutral", "cancelled", "skipped",
                     "timed_out", "action_required", "stale", "startup_failure"}


def _watch_job_status(status: str, conclusion: str | None) -> list:
    if (status not in _WATCH_STATUS or (status == "completed") != (conclusion is not None)
            or (conclusion is not None and conclusion not in _WATCH_CONCLUSION)):
        raise ValueError("invalid job status or conclusion")
    return [status, conclusion]


def heartbeat_snapshot(repo: str, kind: str, number: int) -> dict:
    """Read a single same-repo target. Not an agent tool."""
    _check_repo(repo)
    if type(number) is not int or number <= 0 or kind not in ("pr", "deployment"):
        raise ValueError("expected a PR number or deployment run ID")

    def read(args):
        # Keep each GitHub read short relative to the 60-second poll.
        return json.loads(_run(["gh", *args], timeout=10, raw_stdout=True))

    if kind == "pr":
        pr = read(["pr", "view", str(number), "--repo", f"github.com/{repo}", "--json",
                   "number,state,headRefOid,mergeable,statusCheckRollup"])
        state, head, mergeable = pr["state"], pr["headRefOid"], pr["mergeable"]
        checks = pr["statusCheckRollup"]
        if checks is None:  # gh can return null when there is no rollup.
            checks = []
        if (type(pr["number"]) is not int or pr["number"] != number
                or state not in {"OPEN", "CLOSED", "MERGED"} or not _valid_sha(head)
                or mergeable not in {"MERGEABLE", "CONFLICTING", "UNKNOWN"}
                or not isinstance(checks, list)):
            raise ValueError("invalid PR state")
        normalized = []
        for check in checks:
            if "context" in check:
                name, status = check["context"], check["state"]
                if status not in {"EXPECTED", "PENDING", "SUCCESS", "ERROR", "FAILURE"}:
                    raise ValueError("invalid commit status")
                values = ["context", status, None]
            else:
                name = check["name"]
                # gh may represent a pending check's absent conclusion as an empty string.
                status, conclusion = check["status"].lower(), check["conclusion"]
                if conclusion is not None and not isinstance(conclusion, str):
                    raise ValueError("invalid check conclusion")
                values = ["check", *_watch_job_status(status, conclusion.lower() if conclusion else None)]
            if not isinstance(name, str) or not name.strip():
                raise ValueError("missing check name")
            normalized.append([name, *values])
        return {"state": state, "head": head, "mergeable": mergeable,
                "checks": sorted(normalized, key=json.dumps)}

    endpoint = f"repos/{repo}/actions/runs/{number}"
    run = read(["api", "--hostname", "github.com", endpoint])
    attempt = run["run_attempt"]
    if (type(run["id"]) is not int or run["id"] != number or run["event"] != "push"
            or run["head_branch"] != "main" or run["path"] != ".github/workflows/crew-image.yml"
            or type(attempt) is not int or attempt < 1):
        raise ValueError("expected a crew-image.yml push run on main")
    # shortcut: this workflow fits one page; paginate if it grows beyond 100 jobs.
    payload = read(["api", "--hostname", "github.com", f"{endpoint}/attempts/{attempt}/jobs?per_page=100"])
    jobs = payload["jobs"]
    if (not isinstance(jobs, list) or type(payload["total_count"]) is not int
            or len(jobs) != payload["total_count"]):
        raise ValueError("incomplete deployment job list")
    deploy = [job for job in jobs if job["name"] == "deploy"]
    if len(deploy) > 1:
        raise ValueError("multiple deployment jobs")
    if not deploy:
        return {"deploy": None}
    job = deploy[0]
    return {"deploy": _watch_job_status(job["status"], job["conclusion"])}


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

    def verify(self, repo: str, *, allow_merged: bool = False, expected_base: str | None = None) -> None:
        fields = "headRefOid,headRefName,baseRefName,state,isCrossRepository"
        pr = _pr_view(repo, self.number, fields if expected_base is None else fields + ",baseRefOid")
        if expected_base is not None and pr["baseRefOid"] != expected_base:
            raise RuntimeError("PR base moved since the rebase proof; review again")
        if (not _valid_sha(self.head) or pr["headRefOid"] != self.head
                or pr["headRefName"] != self.branch or pr["baseRefName"] != "main"
                or pr["isCrossRepository"] is not False
                or pr["state"] not in ({"OPEN", "MERGED"} if allow_merged else {"OPEN"})):
            raise RuntimeError(f"PR #{self.number} does not match the pushed task commit on {self.branch}.")


def _rebase_only_base(repo: str, target: TaskPR, approved: str) -> str | None:
    """Return the pinned main SHA if Git proves an exact, clean replay."""
    _check_repo(repo)
    if not (_valid_sha(approved) and _valid_sha(target.head)) or approved == target.head:
        return None
    try:
        pr = _pr_view(repo, target.number,
                      "baseRefOid,baseRefName,headRefOid,headRefName,state,isCrossRepository")
        base = pr["baseRefOid"]
        if (not _valid_sha(base) or pr["baseRefName"] != "main"
                or pr["headRefOid"] != target.head or pr["headRefName"] != target.branch
                or pr["state"] != "OPEN" or pr["isCrossRepository"] is not False):
            return None
        with tempfile.TemporaryDirectory(prefix="crew-rebase-proof-") as directory:
            def git(*args: str) -> str:
                return _run(["git", "-C", directory, *args], raw_stdout=True).strip()

            git("init", "--bare")
            # shortcut: fetch by SHA; retain approved objects separately if old
            # force-pushed commits become unavailable often enough to matter.
            git("fetch", "--no-tags", "--no-write-fetch-head", f"https://github.com/{repo}.git",
                approved, base, target.head)
            old_base = git("merge-base", "--all", approved, base)
            new_base = git("merge-base", "--all", target.head, base)
            if (not (_valid_sha(old_base) and _valid_sha(new_base))
                    or old_base in (new_base, approved) or new_base == target.head):
                return None
            git("merge-base", "--is-ancestor", old_base, new_base)
            replay = git("merge-tree", "--write-tree", "--no-messages",
                         f"--merge-base={old_base}", new_base, approved)
            if _valid_sha(replay) and replay == git("rev-parse", f"{target.head}^{{tree}}"):
                return base
    except (RuntimeError, OSError, ValueError, KeyError, TypeError):
        # A missing object, unsupported merge-tree, or conflict needs normal review.
        pass
    return None


@dataclass
class _ReviewContext:
    issue_number: int | None
    target: TaskPR
    diff_read: bool = False
    expected_base: str | None = None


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
    if review is not None and review.expected_base is not None and base != review.expected_base:
        raise RuntimeError("PR base moved since the rebase proof; review again")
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


def read_issue(repo: str, number: int) -> str:
    """Read an issue's title, body, state, labels, and comments.

    The builder's read route for another issue's decision (the #322
    fix: the builder needed #318's recommendation and its only route
    was fetch_url to the API, blocked by policy). Scope-locked to the
    crew repo; the rendered text is bounded at 20KB like fetch_url.
    """
    _check_repo(repo)
    if type(number) is not int or number <= 0:
        raise ValueError("expected a positive integer issue number")
    issue = json.loads(_run([
        "gh", "issue", "view", str(number), "--repo", repo,
        "--json", "title,body,state,labels,comments",
    ], raw_stdout=True))
    labels = ", ".join(label["name"] for label in issue.get("labels", []))
    body = issue.get("body") or ""
    text = (
        f"Title: {issue.get('title', '')}\n"
        f"State: {issue.get('state', '')}\n"
        f"Labels: {labels}\n\n{body}"
    )
    comments = issue.get("comments", [])
    if comments:
        rendered = "\n\n".join(
            f"Comment by {comment.get('author', {}).get('login', '?')}:\n"
            f"{comment.get('body', '')}"
            for comment in comments
        )
        text += f"\n\nComments:\n{rendered}"
    if len(text) > 20_000:
        text = text[:20_000] + "\n\n[truncated: issue content exceeds the 20KB read bound]"
    return text


def pr_comments(repo: str, pr_number: int) -> str:
    """Read the reviews and comments on a PR.

    read_pr returns title/body/diff only. The builder needs the
    review threads the batch did not carry as text: earlier-attempt
    PRs, CI bot threads. Scope-locked to the crew repo.
    """
    _check_repo(repo)
    if type(pr_number) is not int or pr_number <= 0:
        raise ValueError("expected a positive integer PR number")
    pr = json.loads(_run([
        "gh", "pr", "view", str(pr_number), "--repo", repo,
        "--json", "reviews,comments",
    ], raw_stdout=True))
    parts: list[str] = []
    for review in pr.get("reviews", []):
        author = review.get("author", {}).get("login", "?")
        parts.append(
            f"Review by {author} ({review.get('state', '')}):\n"
            f"{review.get('body', '')}"
        )
    for comment in pr.get("comments", []):
        author = comment.get("author", {}).get("login", "?")
        parts.append(f"Comment by {author}:\n{comment.get('body', '')}")
    return "\n\n".join(parts)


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
    """Open a draft pull request by default. Returns the PR URL. Call only after tests pass.

    Publication gate: refuses when the current tree has no recorded
    full-suite pass (see _require_tested_tree) — the footer check alone
    is not proof the suite passed.
    """
    _check_repo(repo)
    _require_tested_tree()
    _require_pr_footer(body)
    cmd = ["gh", "pr", "create", "--repo", repo, "--head", head,
           "--base", base, "--title", title, "--body", body]
    if draft:
        cmd.append("--draft")
    return _run(cmd)


def open_issue(repo: str, title: str, body: str) -> str:
    """Open an issue. Returns the issue URL.

    The builder's route for needing a human (AGENTS.md tells it to
    open a GitHub issue when it needs one). No label argument — the
    crew files unlabeled, like its own issues. Scope-locked.
    """
    _check_repo(repo)
    return _run([
        "gh", "issue", "create", "--repo", repo,
        "--title", title, "--body", body,
    ])


def comment_on_pr(repo: str, pr_number: int, body: str) -> str:
    """Comment on a pull request."""
    _check_repo(repo)
    return _run(
        ["gh", "pr", "comment", str(pr_number), "--repo", repo, "--body", body]
    )


def comment_on_issue(repo: str, number: int, body: str) -> str:
    """Comment on an issue — the builder's own voice (questions,
    findings), distinct from the batch's plan comments."""
    _check_repo(repo)
    if type(number) is not int or number <= 0:
        raise ValueError("expected a positive integer issue number")
    return _run([
        "gh", "issue", "comment", str(number), "--repo", repo, "--body", body,
    ])


@contextmanager
def review_task_issue(issue_number: int | None, target: TaskPR, *, expected_base: str | None = None):
    """Bind formal review and its diff read to one workflow review attempt."""
    if issue_number is not None and (type(issue_number) is not int or issue_number < 1):
        raise ValueError("issue number must be a positive integer")
    token = _review_context.set(_ReviewContext(issue_number, target, expected_base=expected_base))
    try:
        yield
    finally:
        _review_context.reset(token)


def _valid_finding_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", value) is not None


def record_sign_off(pr_number: int, verdict: str, head_sha: str, notes: str = "",
                    fault_target: str | None = None, finding_id: str | None = None) -> str:
    """Post a formal GitHub review for the exact head SHA returned by read_pr.

    Verdict is 'approved' or 'changes_requested'. Requires the dedicated
    REVIEWER_GITHUB_TOKEN; never uses the crew token to post a review.
    After recording approval, mark an open draft at the approved head ready.

    fault_target is the structured routing signal for a changes_requested
    verdict: "plan" when the findings fault the plan, "build" when they
    fault the build. The router reads this field, not the "Plan fault:"
    line in the notes. An approved sign-off needs no fault target.
    For change requests, finding_id is an optional lowercase slug for
    the primary blocker, reused only when that blocker still applies.
    """
    if type(pr_number) is not int or pr_number <= 0:
        raise ValueError("expected a positive integer PR number")
    if verdict not in ("approved", "changes_requested"):
        raise ValueError(f"verdict must be 'approved' or 'changes_requested', got {verdict!r}")
    if fault_target is not None and fault_target not in ("plan", "build"):
        raise ValueError(f"fault_target must be 'plan' or 'build', got {fault_target!r}")
    if finding_id is not None:
        if not _valid_finding_id(finding_id):
            raise ValueError("finding_id must be a lowercase alphanumeric slug with hyphen-separated segments")
        if verdict != "changes_requested":
            raise ValueError("finding_id is only allowed on changes_requested")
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
        if review.expected_base is None:
            target.verify(ALLOWED_REPO)
        else:
            target.verify(ALLOWED_REPO, expected_base=review.expected_base)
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
        fault_target=fault_target,
        **({"finding_id": finding_id} if finding_id is not None else {}),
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
            if (isinstance(errors, list) and len(errors) == 1 and isinstance(errors[0], dict)
                    and errors[0].get("path") == [operation]):
                message = errors[0].get("message")
                # shortcut: match the diagnostic suffix because GitHub can repeat
                # the prefix; use a dedicated error code if one becomes available.
                if isinstance(message, str) and message.endswith("is in clean status"):
                    raise AutoMergeAlreadyEligible(message) from exc
        raise


def _armable_pr(repo: str, pr_number: int, head: str) -> dict:
    pr = _pr_view(repo, pr_number, "id,headRefOid,state,baseRefName,isCrossRepository,isDraft,"
                  "autoMergeRequest,mergeable,statusCheckRollup")
    if pr["headRefOid"] != head:
        raise RuntimeError("PR head moved since approval; review the new head")
    if (pr["state"] != "OPEN" or pr["baseRefName"] != "main"
            or pr["isCrossRepository"] is not False or pr["isDraft"] is not False):
        raise RuntimeError("shipping requires an open, non-draft PR to main from this repo")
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


class PRBlocker(str):
    """Printable check diagnostic with a stable failure identity."""

    def __new__(cls, text: str, target: str, code: str):
        obj = super().__new__(cls, text)
        obj.signature = FailureSignature("pr", target, code)
        return obj


def _pr_check_state(pr: dict) -> tuple[list[str], list[str]]:
    """Separate actionable failures from checks that are not green yet."""
    blockers, waiting = [], []
    if pr["mergeable"] == "CONFLICTING":
        blockers.append(PRBlocker("Merge conflict with main", "mergeability", "pr_conflicts"))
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
            blockers.append(PRBlocker(f"CI {outcome}: {label}", check["name"], "pr_ci_failed"))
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


def _merge_already_eligible(repo: str, pr_number: int, head: str) -> None:
    """Merge an eligible PR at the approved head after a fresh preflight."""
    _check_repo(repo)
    if _approved_head(pr_number) != head:
        raise RuntimeError("latest approval is not for the requested head")
    pr = _armable_pr(repo, pr_number, head)
    findings = _ship_findings(repo, pr_number, pr)
    _, waiting = _pr_check_state(pr)
    if findings or waiting:
        raise RuntimeError("cannot merge directly: " + "; ".join(findings + waiting))
    result = json.loads(_run([
        "gh", "api", "--hostname", "github.com", "--method", "PUT",
        f"repos/{repo}/pulls/{pr_number}/merge", "-f", "merge_method=merge", "-f", f"sha={head}",
    ], raw_stdout=True))
    if not isinstance(result, dict) or result.get("merged") is not True:
        raise RuntimeError(f"GitHub did not confirm the direct merge of PR #{pr_number}")


def read_file(path: str) -> str:
    """Read a file from the local checkout (must stay inside the repo)."""
    return _inside_repo(path).read_text(encoding="utf-8")


def write_file(path: str, content: str) -> str:
    """Write a file in the local checkout (must stay inside the repo)."""
    target = _inside_repo(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"wrote {path} ({len(content)} bytes)"


def view_file(path: str, start_line: int = 1, end_line: int | None = None) -> str:
    """Read a file with line numbers, optionally a 1-based line range (inclusive).

    The edit tool's read: numbered lines are what str_replace and
    insert anchor on. Same whole-file default as read_file.
    """
    lines = _inside_repo(path).read_text(encoding="utf-8").splitlines()
    if start_line < 1 or (end_line is not None and end_line < start_line):
        raise ValueError(f"invalid line range {start_line}-{end_line} for {path!r}")
    if end_line is None or end_line > len(lines):
        end_line = len(lines)
    if start_line > len(lines) and lines:
        raise ValueError(f"line {start_line} is past the end of {path!r} ({len(lines)} lines)")
    return "\n".join(f"{n}: {lines[n - 1]}" for n in range(start_line, end_line + 1))


def create_file(path: str, content: str) -> str:
    """Create a new file; fails if it already exists — edit it instead."""
    target = _inside_repo(path)
    if target.exists():
        raise ValueError(f"refusing to create {path!r}: it already exists — edit it instead")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return f"created {path} ({len(content)} bytes)"


def edit_file(path: str, old_text: str, new_text: str) -> str:
    """Replace old_text with new_text, exactly once; fails loudly otherwise.

    Exact match, no fuzz: zero matches means the file changed since
    it was read (view it again); more than one means the old text is
    not unique (add surrounding lines). A stale change never lands.
    Semantics follow the MIT-licensed Anthropic computer-use
    reference editor; the implementation is a small built tool, not a
    new dependency, because no widely-used standalone Python
    edit-tool library exists.
    """
    target = _inside_repo(path)
    content = target.read_text(encoding="utf-8")
    count = content.count(old_text)
    if count == 0:
        raise ValueError(
            f"no match for old_text in {path!r} — the file changed since it was "
            "read; view it again and retry with the current text"
        )
    if count > 1:
        raise ValueError(
            f"old_text matches {count} times in {path!r} — make it unique by "
            "adding surrounding lines"
        )
    target.write_text(content.replace(old_text, new_text, 1), encoding="utf-8")
    return f"edited {path}"


def insert_file(path: str, line: int, content: str) -> str:
    """Insert content after the given 1-based line (0 inserts at the top)."""
    target = _inside_repo(path)
    lines = target.read_text(encoding="utf-8").splitlines(keepends=True)
    if line < 0 or line > len(lines):
        raise ValueError(f"line {line} is outside {path!r} (1-{len(lines)})")
    if not content.endswith("\n"):
        content += "\n"
    lines.insert(line, content)
    target.write_text("".join(lines), encoding="utf-8")
    return f"inserted after line {line} in {path}"


# RPC tools for common builder tasks (issue #301). Each is a small,
# typed, single-purpose function in BUILD_FUNCTIONS; the worker builds
# its operations dict from that tuple, so they ride the existing
# blob-mailbox RPC with zero new processes. Each adds a schema to the
# builder's prompt on every call, so add only tools with a concrete use.
# No tool here prints or returns a token.
def search_files(pattern: str, path: str = ".", max_results: int = 50) -> str:
    """Search the checkout for lines matching a regex, `file:line: text`.

    Replaces `grep -r` / `git grep`. Read-only and deterministic.
    `git grep --untracked` covers tracked files and new (untracked)
    ones, and respects .gitignore, so the builder finds what it just
    created too — the #289 gap (the builder investigating a failing
    test could not search for where something is defined). The match
    list is bounded at `max_results`; a truncated list says so.
    """
    if not pattern:
        raise ValueError("search pattern must not be empty")
    if max_results < 1:
        raise ValueError(f"max_results must be at least 1, got {max_results}")
    target = _inside_repo(path)
    relative = target.relative_to(_repo_root())
    pathspec = "." if relative == Path(".") else str(relative)
    out = _run(
        ["git", "grep", "-n", "-I", "-E", "--untracked", "-e", pattern, "--", pathspec],
        max_output=200_000,
        success_codes=(0, 1),
    )
    lines = out.splitlines()
    if not lines:
        return f"no matches for {pattern!r} in {pathspec}"
    truncated = len(lines) > max_results
    lines = lines[:max_results]
    if truncated:
        lines.append(f"... (truncated to {max_results} matches)")
    return "\n".join(lines)


def git_status() -> str:
    """The checkout's branch, working-tree status, and recent log.

    Replaces the step-1 shell calls the builder skill mandates on
    every run (`git branch --show-current`, `git status`, `git log`
    for work an earlier attempt left behind). Read-only and
    deterministic — one call instead of three shell invocations.
    """
    branch = _run(["git", "branch", "--show-current"]) or "(detached HEAD)"
    status = _run(["git", "status", "--short"])
    log = _run(["git", "log", "--oneline", "-10"])
    return (
        f"branch: {branch}\n"
        f"status:\n{status or '(clean)'}\n"
        f"log:\n{log or '(no commits)'}"
    )


def fetch_url(url: str, max_bytes: int = 20000) -> str:
    """GET a public https URL; the response body, bounded at max_bytes.

    Replaces `curl -fsSL <https-url>` (GET only, stdout only, no auth
    headers). The restrictions are enforced in code, not by regex:
    https only, no credentials in the URL, no auth headers sent, and
    a redirect that leaves https is refused. A response longer than
    `max_bytes` is truncated and says so. The #270 need (Retail Prices
    catalog fetch).
    """
    if max_bytes < 1:
        raise ValueError(f"max_bytes must be at least 1, got {max_bytes}")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise ValueError(f"fetch_url allows https only, got scheme {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValueError(f"fetch_url needs a host in {url!r}")
    if parsed.username or parsed.password:
        raise ValueError("fetch_url refuses credentials in the URL")
    where = f"{parsed.hostname}{parsed.path}"
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            if urllib.parse.urlparse(response.geturl()).scheme != "https":
                raise ValueError(
                    "fetch_url refuses a redirect away from https"
                )
            raw = response.read(max_bytes + 1)
    except urllib.error.HTTPError as exc:
        raise ValueError(f"fetch of {where} failed: HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise ValueError(f"fetch of {where} failed: {exc.reason}") from exc
    truncated = len(raw) > max_bytes
    text = raw[:max_bytes].decode("utf-8", errors="replace")
    if truncated:
        text += f"\n... (truncated to {max_bytes} bytes)"
    return text


# A package name is a bare name, optionally with extras or a version
# specifier. Anything else — a URL, a local path, a flag — is refused:
# the denylist's custom-index floor as a parameter check, not a regex.
_BAD_PACKAGE_NAME = re.compile(r"[\s/\\;|&$`<>\"'\n\r]")


def install_package(name: str, upgrade: bool = False) -> str:
    """Install a package from default PyPI into the user site.

    Replaces `python -m pip install --user <name>`. `--user` is baked
    in (system site-packages is root-owned). This is about
    auditability, not unblocking: `pip install` is already in the
    shell allowlist.
    """
    if not name or not isinstance(name, str) or not re.match(r"^[A-Za-z0-9]", name):
        raise ValueError(f"refusing package name {name!r}: bare names only")
    if name.startswith("-") or "://" in name or "@" in name or _BAD_PACKAGE_NAME.search(name):
        raise ValueError(
            f"refusing package name {name!r}: bare names only, no URL, path, or flag"
        )
    cmd = [sys.executable, "-m", "pip", "install", "--user"]
    if upgrade:
        cmd.append("--upgrade")
    cmd.append(name)
    return _run(cmd, timeout=300)


def delete_file(path: str) -> str:
    """Delete a file in the local checkout (must stay inside the repo).

    Closes the gap create/edit/insert leave: the builder had no RPC
    delete, so deletion went through `git rm` in the shell or a
    `python -c` one-liner. The protected-path guard
    (`_refuse_protected_path`) applies here and at the worker layer.
    """
    _refuse_protected_path(path)
    target = _inside_repo(path)
    if not target.exists():
        raise FileNotFoundError(f"{path!r} does not exist")
    if target.is_dir():
        raise ValueError(
            f"refusing to delete directory {path!r} — delete its files instead"
        )
    target.unlink()
    return f"deleted {path}"


def _file_transfer_paths(src: str, dst: str) -> tuple[Path, Path]:
    for path in (src, dst):
        _refuse_protected_path(path)
        if (_repo_root() / path).is_symlink():
            raise ValueError(f"refusing symlink {path!r}")
    source, destination = _inside_repo(src), _inside_repo(dst)
    if not source.is_file():
        raise ValueError(f"source must be a regular file: {src!r}")
    if destination.exists():
        raise FileExistsError(f"destination already exists: {dst!r}")
    if not destination.parent.is_dir():
        raise ValueError(f"destination parent must be an existing directory: {dst!r}")
    # shortcut: validation assumes no concurrent checkout writers, as in the
    # worker's serial RPC loop; use directory handles and atomic no-replace
    # operations if concurrent filesystem mutation is supported.
    return source, destination


def move_file(src: str, dst: str) -> str:
    """Rename a regular file in the worktree without staging it or overwriting a path."""
    source, destination = _file_transfer_paths(src, dst)
    source.rename(destination)
    return f"moved {src} to {dst}"


def copy_file(src: str, dst: str) -> str:
    """Copy a regular file's bytes and mode in the worktree without overwriting a path."""
    source, destination = _file_transfer_paths(src, dst)
    shutil.copy(source, destination)
    return f"copied {src} to {dst}"


def git_diff(ref: str | None = None, path: str | None = None, max_bytes: int = 20000) -> str:
    """The worktree diff, optionally against a ref and/or under a path.

    Replaces `git diff` when the builder checks what changed (syncing,
    reviewing earlier-attempt work). Read-only and deterministic. The
    output is bounded at `max_bytes` and says when it is truncated.
    Kept separate from `git_status` rather than folded in: the status
    call runs on every builder attempt and must stay small, while a
    diff can be large — folding it in would bloat the every-run call.
    """
    if max_bytes < 1:
        raise ValueError(f"max_bytes must be at least 1, got {max_bytes}")
    cmd = ["git", "diff"]
    if ref:
        cmd.append(ref)
    if path:
        target = _inside_repo(path)
        relative = target.relative_to(_repo_root())
        cmd += ["--", "." if relative == Path(".") else str(relative)]
    out = _run(cmd, max_output=max_bytes + 1)
    if not out:
        return "(no differences)"
    if len(out) > max_bytes:
        return out[:max_bytes] + f"\n... (truncated to {max_bytes} bytes)"
    return out


def commit_and_push(message: str) -> str:
    """Stage all changes, commit, push to the task branch, verify the push.

    Replaces the three shell calls the builder ends every task with
    (`git add -A`, `git commit -m`, `git push`), with validation the
    shell calls never had: the message must not be empty, and the
    checkout must be on a task branch (`crew/task-*`). The builder
    never implements on main and never creates a branch, so main and
    any non-task branch are refused. Publication gate: refuses when the
    current tree has no recorded full-suite pass (see
    _require_tested_tree). After the push, the local head SHA is
    compared against the remote head for the branch — the push
    is only reported as done when they match.
    """
    if not message or not message.strip():
        raise ValueError("commit message must not be empty")
    branch = _run(["git", "branch", "--show-current"])
    if not branch:
        raise ValueError("refusing to commit from a detached HEAD")
    if branch == "main" or not _BRANCH_RE.fullmatch(branch):
        raise ValueError(
            f"refusing to commit and push from {branch!r} — task branches only"
        )
    if not _run(["git", "status", "--short"]):
        raise ValueError(f"nothing to commit on {branch}")
    # Publication gate: the exact tree being pushed must have passed
    # the full suite. Checked before staging, so a refusal leaves the
    # worktree untouched.
    _require_tested_tree()
    _run(["git", "add", "-A"])
    _run(["git", "commit", "-m", message])
    _run(["git", "push", "origin", branch])
    head = _run(["git", "rev-parse", "HEAD"])
    remote = _run(["git", "ls-remote", "origin", branch])
    remote_sha = remote.split()[0] if remote.split() else ""
    if remote_sha != head:
        raise RuntimeError(
            f"push verification failed on {branch}: local head {head} "
            f"does not match origin {remote_sha or '(no ref)'}"
        )
    return f"committed and pushed {head} on {branch}"


def git_show(ref: str, path: str | None = None, max_bytes: int = 20000) -> str:
    """A single commit's diff, optionally limited to one path.

    Replaces `git show <ref>` when the builder investigates an
    earlier attempt's commit. Read-only and deterministic. The output
    is bounded at `max_bytes` and says when it is truncated, like
    git_diff. `git_diff` covers worktree-vs-ref; this covers a
    commit's own changes.
    """
    if not ref or not ref.strip():
        raise ValueError("git_show needs a ref")
    if max_bytes < 1:
        raise ValueError(f"max_bytes must be at least 1, got {max_bytes}")
    cmd = ["git", "show", ref]
    if path:
        target = _inside_repo(path)
        relative = target.relative_to(_repo_root())
        cmd += ["--", "." if relative == Path(".") else str(relative)]
    out = _run(cmd, max_output=max_bytes + 1)
    if not out:
        return "(no differences)"
    if len(out) > max_bytes:
        return out[:max_bytes] + f"\n... (truncated to {max_bytes} bytes)"
    return out


def git_blame(path: str, start_line: int, end_line: int) -> str:
    """Who last touched a line range — failure archaeology.

    Replaces `git blame -L <start>,<end> -- <path>` when the builder
    investigates a failing line. Read-only and deterministic. The
    output is bounded by the tool's default output cap.
    """
    if type(start_line) is not int or type(end_line) is not int:
        raise ValueError("blame lines must be integers")
    if start_line < 1 or end_line < start_line:
        raise ValueError(
            "blame range must start at 1 or later and end at or after "
            f"the start, got {start_line}-{end_line}"
        )
    target = _inside_repo(path)
    if not target.is_file():
        raise ValueError(f"git_blame needs a file, got {path!r}")
    relative = target.relative_to(_repo_root())
    return _run([
        "git", "blame", "-L", f"{start_line},{end_line}", "--",
        str(relative),
    ])


def git_restore(path: str) -> str:
    """Discard local changes to a file, restoring it from HEAD.

    Replaces `git restore --source=HEAD --staged --worktree -- <path>`
    when an edit leaves a file in a broken state — recover without
    re-reading and re-creating it. The protected-path guard
    (`_refuse_protected_path`) applies here and at the worker layer.
    Untracked files have no HEAD version to restore; use delete_file
    for those.
    """
    _refuse_protected_path(path)
    target = _inside_repo(path)
    relative = target.relative_to(_repo_root())
    _run([
        "git", "restore", "--source=HEAD", "--staged", "--worktree",
        "--", str(relative),
    ])
    return f"restored {path} from HEAD"


# The builder and its tool calls can run in separate asyncio tasks.
# Share the set by reference, and bind it only during the builder attempt.
_pytest_failures: ContextVar[set[str] | None] = ContextVar("pytest_failures", default=None)

# A pytest run that failed without a parseable node ID — collection
# error, config error, no tests collected — still failed. The failure
# accumulator only holds node IDs, so an unparsed failure would leave
# it empty and the run would look clean. This sentinel stands in for
# the unknown node: it is a real failure entry, cleared only by a
# later full-suite pass, exactly like a named node.
_UNPARSED_PYTEST_FAILURE = "pytest_failed_unparsed"

# Full-suite proof: fingerprint of the exact candidate tree that last
# passed the full offline suite, recorded by run_pytest. commit_and_push
# and open_pr refuse when it is missing or stale. The worker process
# lives for one builder attempt, so the proof is attempt-scoped: a new
# attempt must re-run the full suite even on an unchanged tree, matching
# the rule that a targeted pass never clears earlier failures.
_FULL_SUITE_PROOF: str | None = None


def _candidate_tree_fingerprint() -> str:
    """Fingerprint the exact candidate tree for a full-suite proof.

    One content set: every file's path, mode, and blob hash, tracked
    or not — the tracked worktree tree (via `git stash create`, so
    staged and unstaged tracked changes count) plus untracked files
    (via `git hash-object`, with the mode from the file itself:
    symlink, executable, or plain). A file moving from untracked to
    committed keeps the same path, mode, and blob, so the fingerprint
    survives committing it. Any content edit, mode change, or rebase
    (which moves the merge base with origin/main) changes it.
    """
    stash = _run(["git", "stash", "create"])
    if stash:
        tree = _run(["git", "rev-parse", f"{stash}^{{tree}}"])
    else:
        tree = _run(["git", "rev-parse", "HEAD^{tree}"])
    base = ""
    for ref in ("origin/main", "main"):
        try:
            base = _run(["git", "merge-base", "HEAD", ref])
            break
        except _CommandFailed:
            continue
    entries: dict[str, str] = {}
    ls_tree = _run(["git", "ls-tree", "-r", "-z", tree])
    for entry in ls_tree.split("\0"):
        if not entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, _obj_type, blob = meta.split()
        entries[path] = f"{mode} {blob}"
    untracked = _run(["git", "ls-files", "--others", "--exclude-standard", "-z"])
    for path in (p for p in untracked.split("\0") if p):
        if os.path.islink(path):
            # hash-object follows the link and hashes the target's
            # content; the stored blob is the link target string.
            mode = "120000"
            blob = _run(["git", "hash-object", "--stdin"], stdin=os.readlink(path))
        else:
            blob = _run(["git", "hash-object", path])
            mode = "100755" if os.access(path, os.X_OK) else "100644"
        entries[path] = f"{mode} {blob}"
    content_hash = hashlib.sha256()
    for path in sorted(entries):
        content_hash.update(f"{path}\0{entries[path]}\n".encode("utf-8"))
    digest = hashlib.sha256()
    digest.update(f"{content_hash.hexdigest()}\n{base}\n".encode("utf-8"))
    return digest.hexdigest()


def _require_tested_tree() -> None:
    """Refuse publication when the current tree has no full-suite proof.

    The gate for commit_and_push and open_pr: the tree must match the
    fingerprint recorded by the last passing full-suite run. Any edit,
    rebase, or failed run since then invalidates it, and the builder
    must re-run the full suite with run_pytest (no arguments).
    """
    if _FULL_SUITE_PROOF is None:
        raise ValueError(
            "no recorded full-suite pass for this tree — run the full suite "
            "with run_pytest (no arguments) before pushing or opening a PR"
        )
    if _candidate_tree_fingerprint() != _FULL_SUITE_PROOF:
        raise ValueError(
            "tree changed since the last full-suite pass — run the full suite "
            "with run_pytest (no arguments) again before pushing or opening a PR"
        )

# shortcut: tracks the default pytest short summary, not custom reporters or
# suppressed summaries; use structured pytest reports if those are needed.
_PYTEST_NODE = re.compile(r"^(?:FAILED|ERROR) ([^\s\[]+(?:\[[^\n]*?\])?)(?: - .*)?$", re.MULTILINE)


def _run_offline_pytest(cmd: list[str], *, full_suite: bool) -> str:
    """Contain accidental gh calls from pytest and its descendants."""
    global _FULL_SUITE_PROOF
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
            # Any pytest failure invalidates the full-suite proof: the
            # tree no longer passes, and a later targeted pass must not
            # resurrect it — only a full-suite pass records a new one.
            _FULL_SUITE_PROOF = None
            failures = _pytest_failures.get()
            if failures is not None:
                output = re.sub(r"\x1b\[[0-9;]*m", "", exc.stdout)
                summary = output.rpartition(" short test summary info ")[2]
                nodes = _PYTEST_NODE.findall(summary)
                if full_suite and nodes:
                    failures.clear()
                failures.update(nodes)
                if not nodes:
                    # The run failed but no node ID parsed (collection
                    # error, config error, no tests collected): without
                    # a marker the accumulator stays empty and the run
                    # looks clean. Record the failure explicitly.
                    failures.add(_UNPARSED_PYTEST_FAILURE)
            if attempted.exists():
                raise RuntimeError("pytest attempted to launch gh; mock GitHub calls in offline tests") from exc
            raise
        if attempted.exists():
            raise RuntimeError("pytest attempted to launch gh; mock GitHub calls in offline tests")
        if full_suite and (failures := _pytest_failures.get()) is not None:
            failures.clear()
        if full_suite:
            # The exact tree that just passed, for the publication gate.
            # Fingerprinting is best-effort evidence collection: it must
            # never turn a passing run into an error (a mocked _run in
            # tests, a checkout without git). On any failure, warn and
            # leave the proof unset; publication then refuses with "no
            # recorded pass" instead of recording false proof.
            try:
                _FULL_SUITE_PROOF = _candidate_tree_fingerprint()
            except Exception as exc:  # noqa: BLE001 - fingerprinting must not fail a passing run
                logging.getLogger("crew.tools").warning(
                    "could not fingerprint the tree after a full-suite pass (%s); no proof recorded",
                    exc,
                )
        return result


def run_pytest(extra_args: str = "") -> str:
    """Run the repo test suite. Returns pytest output; raises on failure."""
    args = shlex.split(extra_args)
    return _run_offline_pytest([sys.executable, "-m", "pytest", "-q", *args],
                               full_suite=args in ([], ["-q"]))


def _split_pipeline(command: str) -> tuple[list[str], str | None]:
    """Split a command on pipeline operators, quote-aware.

    Returns (segments, refused): segments is the list of commands
    joined by `|` or `&&` (one element when there is no pipeline);
    refused is the first non-pipeline operator found outside quotes
    (`;`, `||`, `>`, `<`, backtick, `$(`, a newline, or a lone `&`),
    or None. Single quotes are literal; inside double quotes only `
    and $( are active; a backslash escapes the next character outside
    single quotes. This is what the framework's regex policy cannot
    see — regex cannot tell quoted data from operators — and what a
    token check misses: `git status; rm` has the `;` glued to
    `status;`, so no token equals `;`, yet a real shell runs both
    commands. The old argv runner made that harmless (no shell
    interpreted the string); the framework tool runs a real shell, so
    the check must read the string like one.
    """
    segments: list[str] = []
    current: list[str] = []
    state = "plain"  # plain | single | double
    i = 0
    while i < len(command):
        ch = command[i]
        if state == "single":
            if ch == "'":
                state = "plain"
            current.append(ch)
            i += 1
            continue
        if ch == "\\" and state in ("plain", "double"):
            current.append(command[i:i + 2])
            i += 2
            continue
        if state == "double":
            if ch == '"':
                state = "plain"
            elif ch == "`":
                return [], "`"
            elif ch == "$" and i + 1 < len(command) and command[i + 1] == "(":
                return [], "$("
            current.append(ch)
            i += 1
            continue
        # plain state
        if ch == "'":
            state = "single"
            current.append(ch)
        elif ch == '"':
            state = "double"
            current.append(ch)
        elif ch == "|":
            if i + 1 < len(command) and command[i + 1] == "|":
                return [], "||"
            segments.append("".join(current))
            current = []
        elif ch == "&":
            if i + 1 < len(command) and command[i + 1] == "&":
                segments.append("".join(current))
                current = []
                i += 1
            else:
                return [], "&"
        elif ch in ";><\n\r":
            return [], ch
        elif ch == "`":
            return [], "`"
        elif ch == "$" and i + 1 < len(command) and command[i + 1] == "(":
            return [], "$("
        else:
            current.append(ch)
        i += 1
    segments.append("".join(current))
    return segments, None


def _script_denial(command: str, workdir: str | None) -> ShellDecision | None:
    """Deny a script invocation that is not an eligible repo script.

    Returns None when the command is not a script invocation, or when
    it is an eligible script (under scripts/, a regular file, and
    executable for direct invocation). A script path must not contain
    parent traversal.
    """
    python_script = re.match(_PYTHON_SCRIPT, command)
    script = python_script or re.match(_DIRECT_SCRIPT, command)
    if not script:
        return None
    path = Path(script["path"])
    if ".." in path.parts:
        return ShellDecision("deny", "script path must not contain parent traversal")
    try:
        base = Path(workdir or Path.cwd()).resolve()
        target = (base / path).resolve(strict=True)
        if target.is_relative_to(base / "scripts") and target.is_file():
            if python_script or os.access(target, os.X_OK):
                return None
    except (OSError, RuntimeError):
        pass  # An unresolvable path is not eligible.
    return ShellDecision("deny", "expected a regular script under scripts/ (executable for direct invocation)")


def _builder_shell_decision(request: ShellRequest) -> ShellDecision | None:
    """Veto shell operators and ineligible script paths after the allowlist.

    Pipelines (`|` and `&&`) are allowed when every segment is
    allowlisted; `;`, `||`, `>`, `<`, backtick, `$(`, newlines, and a
    lone `&` are still refused. A pipeline segment that matches a
    script pattern must pass the same path eligibility as a
    standalone script invocation. The segment check uses the same
    allowlist patterns (case-insensitive, like the framework's own
    evaluation) so a pipeline cannot smuggle a denied command past
    the first segment.
    """
    segments, refused = _split_pipeline(request.command)
    if refused is not None:
        logging.getLogger("crew.tools").warning(
            "builder shell refused command with shell operator %r: %r",
            refused, request.command,
        )
        return ShellDecision(
            "deny",
            f"refusing command with shell operator {refused!r}: {request.command!r}",
        )
    if len(segments) == 1:
        return _script_denial(request.command.strip(), request.workdir)
    for segment in segments:
        seg = segment.strip()
        if not seg:
            return ShellDecision(
                "deny",
                f"refusing pipeline with an empty segment: {request.command!r}",
            )
        # A pipeline segment is often a bare command (e.g. `| head`,
        # `| cat`) — the allowlist patterns that require a trailing
        # space (`^head `) would not match it. Check the segment with
        # a trailing space appended too, so a bare command matches the
        # same pattern its argument form does. This does not widen
        # `^git ` to `git-apply` (the char after `git` is `-`, not a
        # space), so the git-apply ban still holds; and `$`-anchored
        # patterns (curl) still match on the un-spaced form.
        if not any(
            re.search(pattern, seg, re.IGNORECASE)
            or re.search(pattern, seg + " ", re.IGNORECASE)
            for pattern in _SHELL_POLICY_ALLOWLIST
        ):
            return ShellDecision(
                "deny",
                f"refusing pipeline segment that is not allowlisted: {seg!r}",
            )
        denial = _script_denial(seg, request.workdir)
        if denial is not None:
            return denial
    return None


def build_builder_shell_policy() -> ShellPolicy:
    """The builder's shell policy: denylist, allowlist, operator and path checks.

    Evaluation order is the framework's (denylist, allowlist, custom):
    `git apply` is denied even though it starts with `git `, a command
    outside the allowlist is denied, and the custom callback refuses
    standalone shell operators and pipelines with a non-allowlisted
    segment (a pipeline of allowlisted commands is allowed). pytest is
    not in the allowlist (see _SHELL_POLICY_ALLOWLIST) — tests run only
    through run_pytest.
    """
    return ShellPolicy(
        denylist=_SHELL_POLICY_DENYLIST,
        allowlist=_SHELL_POLICY_ALLOWLIST,
        custom=_builder_shell_decision,
    )


def build_builder_shell(
    workdir: str | None = None,
    env: dict[str, str] | None = None,
    clean_env: bool = False,
) -> LocalShellTool:
    """The builder's shell: the framework's LocalShellTool, stateless.

    Stateless mode spawns a fresh subprocess per call — the same shape
    as the hand-rolled run_shell it replaces — so no session state
    leaks across builder attempts or rework rounds, and there is
    nothing to close. The framework recommends stateless for a shared
    instance. workdir defaults to the repo checkout; each command is
    re-anchored there.

    env / clean_env: by default the shell inherits os.environ (the
    framework default). The sandbox worker passes clean_env=True with
    an explicit minimal env (PATH, HOME, GH_CONFIG_DIR, GH_HOST and
    the git/gh prompt flags) so the builder's shell sees only what it
    needs: the installation token reaches git/gh through the hosts.yml
    config file, never through env vars. This is load-bearing — the
    canary gate requires GITHUB_TOKEN, GH_TOKEN and
    REVIEWER_GITHUB_TOKEN to read absent in the builder's shell, and
    inheriting os.environ let those names (carrying the installation
    token) leak in from a source outside the crew code. No crew code
    sets them; the worker container starts with only the two mailbox
    URLs. clean_env removes the inheritance path entirely.

    approval_mode="never_require": the crew has no human approving
    each shell call — the hand-rolled tool executed directly too.
    The boundary here is the container plus this policy plus the
    task spend/time limits, NOT per-call approval; the framework's
    warning is acknowledged by acknowledge_unsafe=True. Do not flip
    this to always_require without a human in the loop to approve.
    timeout=300 keeps the old run_shell timeout (a fetch on a slow
    link); the framework's 30s default would kill it. Output caps
    keep the old ~20KB diagnostic cap (~5k tokens).
    """
    return LocalShellTool(
        mode="stateless",
        workdir=workdir if workdir is not None else str(_repo_root()),
        confine_workdir=True,
        env=env,
        clean_env=clean_env,
        policy=build_builder_shell_policy(),
        timeout=300,
        max_stdout_bytes=_MAX_OUTPUT,
        max_stderr_bytes=_MAX_OUTPUT,
        approval_mode="never_require",
        acknowledge_unsafe=True,
        on_command=lambda command: logging.getLogger("crew.tools").info(
            "builder shell: %s", command
        ),
    )


# Framework wrappers. Plain functions above stay directly callable (and
# testable without the framework); these are what the agents receive.
# NOTE: there is deliberately no check_credit tool. Credit is enforced
# in code by the loop (orchestration.run_task refuses to start a task
# past the budget/deadline) — the agents must never check it themselves:
# the instruction to check before acting looped forever, each check
# re-sending full history as prompt tokens, and repeated checks
# preceded a 400 about a missing tool call.
# The worker uses BUILD_FUNCTIONS and its own LocalShellTool. The
# Builder agent gets only the RPC wrappers in sandbox.remote_tools.
# write_file is NOT in BUILD_TOOLS either: the
# builder edits only with the edit tool (view/create/str_replace/
# insert); write_file stays in ALL_TOOLS as the whole-file primitive.
READ_TOOLS = [tool(f) for f in (
    read_file, list_branches, list_open_prs, list_repo_files,
)]
BUILD_FUNCTIONS = (
    read_repo_file, read_file, view_file, create_file, edit_file, insert_file,
    search_files, git_status, fetch_url, install_package, delete_file, git_diff,
    move_file, copy_file,
    run_pytest, open_pr, comment_on_pr, list_branches, list_open_prs, pr_checks,
    read_issue,
    open_issue, list_issues, pr_comments, comment_on_issue,
    commit_and_push, git_show, git_blame, git_restore, list_repo_files,
)
BUILD_TOOLS = [tool(f) for f in BUILD_FUNCTIONS]
REVIEW_TOOLS = [tool(f) for f in (
    read_repo_file, read_file, comment_on_pr, record_sign_off, pr_checks,
    read_pr, list_open_prs, check_review_sign_off,
    view_file, search_files, git_status, git_diff, git_show, git_blame,
    list_repo_files, list_branches, read_issue, list_issues, pr_comments, fetch_url,
)]
MERGE_TOOLS = [tool(f) for f in (
    comment_on_pr, check_review_sign_off, pr_checks,
)]
ALL_TOOLS = [tool(f) for f in (
    read_repo_file, open_pr, comment_on_pr,
    read_file, view_file, create_file, edit_file, insert_file, write_file,
    search_files, git_status, fetch_url, install_package, delete_file, git_diff,
    run_pytest, record_sign_off, check_review_sign_off,
    list_branches, list_open_prs, list_repo_files, pr_checks, read_pr,
    read_issue,
    open_issue, list_issues, pr_comments, comment_on_issue,
    commit_and_push, git_show, git_blame, git_restore,
)]

__all__ = [
    "read_repo_file", "open_pr", "comment_on_pr", "merge_pr",
    "read_file", "view_file", "create_file", "edit_file", "insert_file",
    "search_files", "git_status", "fetch_url", "install_package",
    "delete_file", "git_diff",
    "write_file", "run_pytest",
    "build_builder_shell_policy", "build_builder_shell",
    "record_sign_off", "check_review_sign_off",
    "list_branches", "list_open_prs", "list_repo_files", "pr_checks", "read_pr",
    "read_issue",
    "open_issue", "list_issues", "pr_comments", "comment_on_issue",
    "commit_and_push", "git_show", "git_blame", "git_restore",
    "task_branch_name", "ensure_task_branch",
    "ALLOWED_REPOS", "GHCR_IMAGE", "image_for_commit", "assert_repo_allowed",
    "READ_TOOLS", "BUILD_TOOLS", "REVIEW_TOOLS", "MERGE_TOOLS", "ALL_TOOLS",
]
