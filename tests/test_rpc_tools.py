"""Builder RPC tests against disposable checkouts, with network and pip stubbed."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from conftest import require_crew


@pytest.fixture
def tools_mod():
    return require_crew("tools")


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _write(workdir: Path, name: str, text: str) -> Path:
    path = workdir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def git_repo(workdir):
    _git("init", "-b", "main")
    _git("config", "user.name", "Offline Test")
    _git("config", "user.email", "test@example.com")
    _write(workdir, "a.py", 'def hello():\n    return "needle here"\n')
    _write(workdir, "b.py", "nothing to see\n")
    _git("add", "a.py", "b.py")
    _git("commit", "-m", "start")
    # Untracked files: search must find them too (git grep --untracked).
    _write(workdir, "c.py", "needle again\nneedle twice\n")
    _write(workdir, "u.py", "untracked needle\n")
    return workdir


def test_rpc_tools_in_build_functions(tools_mod):
    names = [f.__name__ for f in tools_mod.BUILD_FUNCTIONS]
    tool_names = [t.name for t in tools_mod.BUILD_TOOLS]
    for name in (
        "search_files", "git_status", "fetch_url",
        "install_package", "delete_file", "git_diff", "move_file", "copy_file",
    ):
        assert name in names, name
        assert name in tool_names, name
    assert "write_file" not in tool_names


def test_search_files_finds_tracked_and_untracked(tools_mod, git_repo):
    assert tools_mod.search_files("needle") == (
        'a.py:2:    return "needle here"\n'
        "c.py:1:needle again\n"
        "c.py:2:needle twice\n"
        "u.py:1:untracked needle"
    )


def test_search_files_bounds_results(tools_mod, git_repo):
    assert tools_mod.search_files("needle", max_results=2) == (
        'a.py:2:    return "needle here"\n'
        "c.py:1:needle again\n"
        "... (truncated to 2 matches)"
    )


def test_search_files_no_matches(tools_mod, git_repo):
    assert tools_mod.search_files("zzz-no-such-string") == (
        "no matches for 'zzz-no-such-string' in ."
    )


def test_search_files_scoped_to_path(tools_mod, git_repo):
    assert tools_mod.search_files("needle", path="a.py") == (
        'a.py:2:    return "needle here"'
    )


def test_search_files_rejects_outside_repo(tools_mod, git_repo):
    with pytest.raises(ValueError, match="outside the repo"):
        tools_mod.search_files("needle", path="../outside")


def test_search_files_rejects_empty_pattern(tools_mod, git_repo):
    with pytest.raises(ValueError, match="must not be empty"):
        tools_mod.search_files("")


def test_search_files_bad_regex_raises(tools_mod, git_repo):
    with pytest.raises(RuntimeError, match="exit 128"):
        tools_mod.search_files("(")


def test_git_status_formats_branch_status_log(tools_mod, monkeypatch):
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[:2] == ["git", "branch"]:
            return "crew/task-301"
        if cmd[:2] == ["git", "status"]:
            return " M crew/tools.py\n?? new.py"
        if cmd[:2] == ["git", "log"]:
            return "abc1234 first\ndef5678 second"
        raise AssertionError(cmd)

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    assert tools_mod.git_status() == (
        "branch: crew/task-301\n"
        "status:\n M crew/tools.py\n?? new.py\n"
        "log:\nabc1234 first\ndef5678 second"
    )
    assert calls == [
        ["git", "branch", "--show-current"],
        ["git", "status", "--short"],
        ["git", "log", "--oneline", "-10"],
    ]


def test_git_status_clean_and_detached(tools_mod, monkeypatch):
    def fake_run(cmd, **kwargs):
        if cmd[:2] == ["git", "branch"]:
            return ""
        if cmd[:2] == ["git", "status"]:
            return ""
        if cmd[:2] == ["git", "log"]:
            return ""
        raise AssertionError(cmd)

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    assert tools_mod.git_status() == (
        "branch: (detached HEAD)\nstatus:\n(clean)\nlog:\n(no commits)"
    )


def test_git_status_live_in_real_repo(tools_mod):
    out = tools_mod.git_status()
    branch = _git("branch", "--show-current").strip()
    assert f"branch: {branch}" in out
    assert "log:" in out


class _FakeResponse:
    def __init__(self, body: bytes, url: str):
        self._body = body
        self._url = url

    def read(self, n: int = -1) -> bytes:
        return self._body[:n] if n >= 0 else self._body

    def geturl(self) -> str:
        return self._url

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def fake_urlopen(monkeypatch):
    seen = {}

    def fake(request, timeout=None):
        seen["request"] = request
        seen["timeout"] = timeout
        return seen["response"]

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    return seen


def test_fetch_url_returns_body(tools_mod, fake_urlopen):
    fake_urlopen["response"] = _FakeResponse(b'{"a": 1}', "https://example.com/x")
    assert tools_mod.fetch_url("https://example.com/x") == '{"a": 1}'


def test_fetch_url_sends_get_without_auth(tools_mod, fake_urlopen):
    fake_urlopen["response"] = _FakeResponse(b"ok", "https://example.com/x")
    tools_mod.fetch_url("https://example.com/x")
    request = fake_urlopen["request"]
    assert request.get_method() == "GET"
    assert request.full_url == "https://example.com/x"
    assert not request.has_header("Authorization")
    assert fake_urlopen["timeout"] == 30


def test_fetch_url_truncates(tools_mod, fake_urlopen):
    fake_urlopen["response"] = _FakeResponse(b"x" * 30, "https://example.com/x")
    assert tools_mod.fetch_url("https://example.com/x", max_bytes=10) == (
        "x" * 10 + "\n... (truncated to 10 bytes)"
    )


def test_fetch_url_rejects_http(tools_mod):
    with pytest.raises(ValueError, match="https only"):
        tools_mod.fetch_url("http://example.com/")


def test_fetch_url_rejects_credentials(tools_mod):
    with pytest.raises(ValueError, match="credentials"):
        tools_mod.fetch_url("https://user:pass@example.com/x")


def test_fetch_url_rejects_missing_host(tools_mod):
    with pytest.raises(ValueError, match="needs a host"):
        tools_mod.fetch_url("https://")


def test_fetch_url_rejects_redirect_to_http(tools_mod, fake_urlopen):
    fake_urlopen["response"] = _FakeResponse(b"ok", "http://example.com/x")
    with pytest.raises(ValueError, match="redirect away from https"):
        tools_mod.fetch_url("https://example.com/x")


def test_fetch_url_http_error(tools_mod, monkeypatch):
    def failing(request, timeout=None):
        raise urllib.error.HTTPError(request.full_url, 404, "Not Found", None, None)

    monkeypatch.setattr(urllib.request, "urlopen", failing)
    with pytest.raises(ValueError, match="HTTP 404"):
        tools_mod.fetch_url("https://example.com/x")


def test_fetch_url_network_error(tools_mod, monkeypatch):
    def failing(request, timeout=None):
        raise urllib.error.URLError("boom")

    monkeypatch.setattr(urllib.request, "urlopen", failing)
    with pytest.raises(ValueError, match="boom"):
        tools_mod.fetch_url("https://example.com/x")


def test_install_package_command(tools_mod, monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["timeout"] = kwargs.get("timeout")
        return "installed"

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    assert tools_mod.install_package("litellm") == "installed"
    assert seen["cmd"] == [
        sys.executable, "-m", "pip", "install", "--user", "litellm",
    ]
    assert seen["timeout"] == 300


def test_install_package_upgrade_and_version(tools_mod, monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return "installed"

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    tools_mod.install_package("litellm==1.0.0", upgrade=True)
    assert seen["cmd"] == [
        sys.executable, "-m", "pip", "install", "--user", "--upgrade",
        "litellm==1.0.0",
    ]


@pytest.mark.parametrize("bad", [
    "",
    "--index-url",
    "--extra-index-url",
    "https://example.com/pkg.tar.gz",
    "git+https://github.com/x/y",
    "foo/bar",
    "foo@bar",
    "foo bar",
    "./foo",
    "../foo",
    "foo;rm",
])
def test_install_package_rejects(tools_mod, bad):
    with pytest.raises(ValueError, match="bare names only"):
        tools_mod.install_package(bad)


def test_delete_file_removes_file(tools_mod, workdir):
    _write(workdir, "victim.txt", "x")
    assert tools_mod.delete_file("victim.txt") == "deleted victim.txt"
    assert not (workdir / "victim.txt").exists()


def test_delete_file_missing(tools_mod, workdir):
    with pytest.raises(FileNotFoundError):
        tools_mod.delete_file("nope.py")


def test_delete_file_refuses_directory(tools_mod, workdir):
    (workdir / "subdir").mkdir()
    with pytest.raises(ValueError, match="refusing to delete directory"):
        tools_mod.delete_file("subdir")


def test_delete_file_refuses_absolute(tools_mod, workdir):
    _write(workdir, "a.py", "x")
    # Absolute, even inside the repo: the guard refuses absolute paths.
    with pytest.raises(ValueError, match="refusing protected path"):
        tools_mod.delete_file(str(workdir / "a.py"))


def test_delete_file_refuses_dotdot(tools_mod, workdir):
    with pytest.raises(ValueError, match="outside the repo"):
        tools_mod.delete_file("../a.py")


def test_delete_file_refuses_dotdot_inside(tools_mod, workdir):
    _write(workdir, "sub/a.py", "x")
    with pytest.raises(ValueError, match="refusing protected path"):
        tools_mod.delete_file("sub/../a.py")


def test_delete_file_refuses_workflow(tools_mod, workdir):
    _write(workdir, ".github/workflows/ci.yml", "name: ci\n")
    with pytest.raises(ValueError, match="refusing protected path"):
        tools_mod.delete_file(".github/workflows/ci.yml")


def test_delete_file_refuses_git(tools_mod, workdir):
    with pytest.raises(ValueError, match="refusing protected path"):
        tools_mod.delete_file(".git/config")


def test_worker_refuses_protected_delete(tools_mod, workdir):
    worker_mod = require_crew("sandbox_worker")
    request = {
        "operation": "delete_file",
        "arguments": {"path": ".github/workflows/ci.yml"},
    }
    result = asyncio.run(
        worker_mod.execute(
            request, {"delete_file": tools_mod.delete_file}, "crew/task-301"
        )
    )
    assert result["ok"] is False
    assert "protected" in result["text"]


def test_worker_allows_plain_delete(tools_mod, workdir):
    worker_mod = require_crew("sandbox_worker")
    _write(workdir, "victim.txt", "x")
    request = {
        "operation": "delete_file",
        "arguments": {"path": "victim.txt"},
    }
    result = asyncio.run(
        worker_mod.execute(
            request, {"delete_file": tools_mod.delete_file}, "crew/task-301"
        )
    )
    assert result["ok"] is True
    assert result["text"] == "deleted victim.txt"
    assert not (workdir / "victim.txt").exists()


@pytest.fixture(params=["move_file", "copy_file"])
def transfer(request, tools_mod, workdir, monkeypatch):
    worker = require_crew("sandbox_worker")
    operations = {func.__name__: func for func in tools_mod.BUILD_FUNCTIONS}

    def forbid_process(*args, **kwargs):
        pytest.fail("file transfers must not launch subprocesses")

    monkeypatch.setattr(subprocess, "Popen", forbid_process)

    def invoke(src, dst):
        call = {"operation": request.param, "arguments": {"src": src, "dst": dst}}
        return asyncio.run(worker.execute(call, operations, "crew/task-303"))

    return request.param, invoke


def test_worker_transfers_file(transfer, workdir):
    operation, invoke = transfer
    source = workdir / "src.txt"
    source.write_bytes(b"\x00hello\n")
    source.chmod(0o751)
    (workdir / "sub").mkdir()
    result = invoke("src.txt", "sub/dst.txt")
    assert result["ok"], result["text"]
    destination = workdir / "sub/dst.txt"
    assert destination.read_bytes() == b"\x00hello\n"
    assert destination.stat().st_mode & 0o777 == 0o751
    if operation == "move_file":
        assert not source.exists()
    else:
        assert source.read_bytes() == b"\x00hello\n"


@pytest.mark.parametrize("argument", ["src", "dst"])
@pytest.mark.parametrize("case, error", [
    ("workflow", "protected path"),
    ("git", "protected path"),
    ("absolute", "protected path"),
    ("dotdot", "protected path"),
    ("outside", "outside the repo"),
    ("protected_parent_link", "protected path"),
    ("outside_parent_link", "outside the repo"),
    ("leaf_link", "refusing symlink"),
    ("dangling_leaf_link", "refusing symlink"),
])
def test_worker_transfer_refuses_unsafe_paths(transfer, workdir, monkeypatch, argument, case, error):
    _, invoke = transfer
    root = workdir / "checkout"
    source = _write(root, "src.txt", "source")
    protected = _write(root, ".github/workflows/ci.yml", "workflow")
    config = _write(root, ".git/config", "git config")
    outside = _write(workdir, "outside.txt", "outside")
    (root / "sub").mkdir()
    (root / "protected-link").symlink_to(protected.parent, target_is_directory=True)
    (root / "outside-link").symlink_to(workdir, target_is_directory=True)
    (root / "leaf-link").symlink_to("src.txt")
    (root / "dangling").symlink_to("missing.txt")
    monkeypatch.chdir(root)
    unsafe = {
        "workflow": ".github/workflows/ci.yml",
        "git": ".git/config",
        "absolute": str(source),
        "dotdot": "sub/../src.txt",
        "outside": "../outside.txt",
        "protected_parent_link": "protected-link/ci.yml",
        "outside_parent_link": "outside-link/outside.txt",
        "leaf_link": "leaf-link",
        "dangling_leaf_link": "dangling",
    }[case]
    args = {"src": "src.txt", "dst": "dst.txt"}
    args[argument] = unsafe
    result = invoke(**args)
    assert not result["ok"] and error in result["text"], result
    assert source.read_text() == "source"
    assert protected.read_text() == "workflow"
    assert config.read_text() == "git config"
    assert outside.read_text() == "outside"
    assert not (root / "dst.txt").exists()
    assert not (root / "missing.txt").exists()
    assert (root / "leaf-link").readlink() == Path("src.txt")
    assert (root / "dangling").readlink() == Path("missing.txt")


def test_worker_transfer_does_not_overwrite(transfer, workdir):
    _, invoke = transfer
    source = _write(workdir, "src.txt", "source")
    destination = _write(workdir, "dst.txt", "keep me")
    result = invoke("src.txt", "dst.txt")
    assert not result["ok"] and "already exists" in result["text"], result
    assert source.read_text() == "source"
    assert destination.read_text() == "keep me"


@pytest.mark.parametrize("src, dst, error", [
    ("sub", "dst.txt", "regular file"),
    ("missing.txt", "dst.txt", "regular file"),
    ("src.txt", "missing/dst.txt", "existing directory"),
    ("src.txt", "sub", "already exists"),
])
def test_worker_transfer_requires_regular_source_and_new_destination(transfer, workdir, src, dst, error):
    _, invoke = transfer
    source = _write(workdir, "src.txt", "source")
    (workdir / "sub").mkdir()
    result = invoke(src, dst)
    assert not result["ok"] and error in result["text"], result
    assert source.read_text() == "source"
    assert {path.name for path in workdir.iterdir()} == {"src.txt", "sub"}
    assert list((workdir / "sub").iterdir()) == []


def test_git_diff_no_ref(tools_mod, monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        # The real _run strips its output; the fake mirrors that.
        return "diff --git a/x b/x\n+new line"

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    assert tools_mod.git_diff() == "diff --git a/x b/x\n+new line"
    assert seen["cmd"] == ["git", "diff"]


def test_git_diff_with_ref_and_path(tools_mod, workdir, monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return "diff output"

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    (workdir / "crew").mkdir()
    assert tools_mod.git_diff(ref="HEAD~1", path="crew") == "diff output"
    assert seen["cmd"] == ["git", "diff", "HEAD~1", "--", "crew"]


def test_git_diff_no_differences(tools_mod, monkeypatch):
    monkeypatch.setattr(tools_mod, "_run", lambda cmd, **kwargs: "")
    assert tools_mod.git_diff() == "(no differences)"


def test_git_diff_truncates(tools_mod, monkeypatch):
    monkeypatch.setattr(
        tools_mod, "_run", lambda cmd, **kwargs: "d" * 25
    )
    assert tools_mod.git_diff(max_bytes=10) == (
        "d" * 10 + "\n... (truncated to 10 bytes)"
    )


def test_git_diff_rejects_outside_path(tools_mod, workdir):
    with pytest.raises(ValueError, match="outside the repo"):
        tools_mod.git_diff(path="../x")


# --- GitHub RPC tools (#325; read_issue landed in #328) ---


def test_open_issue_creates_issue_and_returns_url(tools_mod, monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return "https://github.com/warni001/agent-crew/issues/400"

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    url = tools_mod.open_issue(
        "warni001/agent-crew", "Need a human decision", "The planner is stuck on X."
    )
    assert url == "https://github.com/warni001/agent-crew/issues/400"
    assert calls == [
        ["gh", "issue", "create", "--repo", "warni001/agent-crew",
         "--title", "Need a human decision", "--body", "The planner is stuck on X."],
    ]


def test_open_issue_refuses_other_repos(tools_mod, monkeypatch):
    monkeypatch.setattr(tools_mod, "_run", lambda cmd, **kwargs: "")
    with pytest.raises(ValueError, match="scope lock"):
        tools_mod.open_issue("someone-else/other-repo", "T", "B")


def test_list_issues_defaults_to_open(tools_mod, monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return '[{"number": 325, "title": "GitHub RPC tools", "labels": []}]'

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    out = tools_mod.list_issues("warni001/agent-crew")
    assert "325" in out
    assert calls == [
        ["gh", "issue", "list", "--repo", "warni001/agent-crew",
         "--state", "open", "--json", "number,title,labels"],
    ]


def test_list_issues_filters_by_label_and_search(tools_mod, monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return "[]"

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    tools_mod.list_issues("warni001/agent-crew", label="crew-task", query="allowlist")
    assert calls == [
        ["gh", "issue", "list", "--repo", "warni001/agent-crew",
         "--state", "open", "--json", "number,title,labels",
         "--label", "crew-task", "--search", "allowlist"],
    ]


def test_list_issues_rejects_bad_state(tools_mod, monkeypatch):
    monkeypatch.setattr(tools_mod, "_run", lambda cmd, **kwargs: "")
    with pytest.raises(ValueError, match="open, closed, or all"):
        tools_mod.list_issues("warni001/agent-crew", state="bogus")


def test_list_issues_refuses_other_repos(tools_mod, monkeypatch):
    monkeypatch.setattr(tools_mod, "_run", lambda cmd, **kwargs: "")
    with pytest.raises(ValueError, match="scope lock"):
        tools_mod.list_issues("someone-else/other-repo")


def test_pr_comments_returns_reviews_and_comments(tools_mod, monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return json.dumps(dict(
            reviews=[
                {"author": {"login": "muse-code-agent"}, "state": "CHANGES_REQUESTED",
                 "body": "The tests are correct; only the CI prerequisite blocks."},
            ],
            comments=[
                {"author": {"login": "warni001"}, "body": "Rebased onto main."},
            ],
        ))

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    out = tools_mod.pr_comments("warni001/agent-crew", 319)
    assert calls == [
        ["gh", "pr", "view", "319", "--repo", "warni001/agent-crew",
         "--json", "reviews,comments"],
    ]
    assert "Review by muse-code-agent (CHANGES_REQUESTED):" in out
    assert "The tests are correct" in out
    assert "Comment by warni001:" in out
    assert "Rebased onto main." in out


def test_pr_comments_rejects_bad_number(tools_mod, monkeypatch):
    monkeypatch.setattr(tools_mod, "_run", lambda cmd, **kwargs: "")
    with pytest.raises(ValueError, match="positive integer"):
        tools_mod.pr_comments("warni001/agent-crew", 0)


def test_pr_comments_refuses_other_repos(tools_mod, monkeypatch):
    monkeypatch.setattr(tools_mod, "_run", lambda cmd, **kwargs: "")
    with pytest.raises(ValueError, match="scope lock"):
        tools_mod.pr_comments("someone-else/other-repo", 1)


def test_comment_on_issue_posts_and_returns_url(tools_mod, monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return "https://github.com/warni001/agent-crew/issues/325#issuecomment-1"

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    out = tools_mod.comment_on_issue(
        "warni001/agent-crew", 325, "Question: which order should these land in?"
    )
    assert "issuecomment-1" in out
    assert calls == [
        ["gh", "issue", "comment", "325", "--repo", "warni001/agent-crew",
         "--body", "Question: which order should these land in?"],
    ]


def test_comment_on_issue_rejects_bad_number(tools_mod, monkeypatch):
    monkeypatch.setattr(tools_mod, "_run", lambda cmd, **kwargs: "")
    with pytest.raises(ValueError, match="positive integer"):
        tools_mod.comment_on_issue("warni001/agent-crew", -1, "x")


def test_comment_on_issue_refuses_other_repos(tools_mod, monkeypatch):
    monkeypatch.setattr(tools_mod, "_run", lambda cmd, **kwargs: "")
    with pytest.raises(ValueError, match="scope lock"):
        tools_mod.comment_on_issue("someone-else/other-repo", 1, "x")


def test_github_rpc_tools_are_in_builder_toolset(tools_mod):
    names = [t.name for t in tools_mod.BUILD_TOOLS]
    for name in ("open_issue", "list_issues", "pr_comments", "comment_on_issue"):
        assert name in names
    all_names = [t.name for t in tools_mod.ALL_TOOLS]
    for name in ("open_issue", "list_issues", "pr_comments", "comment_on_issue"):
        assert name in all_names


# --- Builder workflow RPC tools (#326; package_versions dropped) ---


@pytest.fixture
def git_repo_with_remote(tmp_path, monkeypatch):
    """A working repo with a local bare repo as its origin, on a task branch."""
    remote = tmp_path / "remote.git"
    subprocess.run(
        ["git", "init", "--bare", str(remote)],
        check=True, capture_output=True, text=True,
    )
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    _git("init", "-b", "main")
    _git("config", "user.name", "Offline Test")
    _git("config", "user.email", "test@example.com")
    _git("remote", "add", "origin", str(remote))
    _write(workdir, "a.py", "x = 1\n")
    _git("add", "a.py")
    _git("commit", "-m", "start")
    _git("push", "-u", "origin", "main")
    _git("checkout", "-b", "crew/task-326")
    return workdir


def test_commit_and_push_commits_pushes_and_verifies(tools_mod, git_repo_with_remote, monkeypatch):
    _write(git_repo_with_remote, "a.py", "x = 2\n")
    # Publication now requires a recorded full-suite pass for this tree.
    monkeypatch.setattr(
        tools_mod, "_FULL_SUITE_PROOF", tools_mod._candidate_tree_fingerprint()
    )
    out = tools_mod.commit_and_push("Change x to 2")
    head = _git("rev-parse", "HEAD").strip()
    assert head in out
    assert "crew/task-326" in out
    remote_head = _git("ls-remote", "origin", "crew/task-326").split()[0]
    assert remote_head == head
    assert _git("status", "--short").strip() == ""


def test_commit_and_push_refuses_empty_message(tools_mod, git_repo_with_remote):
    _write(git_repo_with_remote, "a.py", "x = 2\n")
    with pytest.raises(ValueError, match="must not be empty"):
        tools_mod.commit_and_push("   ")


def test_commit_and_push_refuses_main(tools_mod, git_repo_with_remote):
    _git("checkout", "main")
    _write(git_repo_with_remote, "a.py", "x = 2\n")
    with pytest.raises(ValueError, match="task branches only"):
        tools_mod.commit_and_push("Change x")


def test_commit_and_push_refuses_non_task_branch(tools_mod, git_repo_with_remote):
    _git("checkout", "-b", "feature/x")
    _write(git_repo_with_remote, "a.py", "x = 2\n")
    with pytest.raises(ValueError, match="task branches only"):
        tools_mod.commit_and_push("Change x")


def test_commit_and_push_refuses_nothing_to_commit(tools_mod, git_repo_with_remote):
    with pytest.raises(ValueError, match="nothing to commit"):
        tools_mod.commit_and_push("No changes here")


def test_commit_and_push_refuses_mismatched_push(tools_mod, monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        if cmd[:2] == ["git", "branch"]:
            return "crew/task-326"
        if cmd[:2] == ["git", "status"]:
            return " M a.py"
        if cmd[:2] == ["git", "rev-parse"]:
            return "aaa111aaa111aaa111aaa111aaa111aaa111aaa1"
        if cmd[:2] == ["git", "ls-remote"]:
            return "bbb222bbb222bbb222bbb222bbb222bbb222bbb2\trefs/heads/crew/task-326"
        return ""

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    # The gate must pass to reach the push verification: stub the
    # fingerprint so the recorded proof matches this tree.
    monkeypatch.setattr(tools_mod, "_candidate_tree_fingerprint", lambda: "proof")
    monkeypatch.setattr(tools_mod, "_FULL_SUITE_PROOF", "proof")
    with pytest.raises(RuntimeError, match="push verification failed"):
        tools_mod.commit_and_push("Change x")
    assert ["git", "add", "-A"] in calls
    assert ["git", "commit", "-m", "Change x"] in calls
    assert ["git", "push", "origin", "crew/task-326"] in calls


def test_git_show_returns_commit_diff(tools_mod, git_repo):
    _write(git_repo, "a.py", 'def hello():\n    return "changed"\n')
    _git("add", "a.py")
    _git("commit", "-m", "second")
    sha = _git("rev-parse", "HEAD").strip()
    out = tools_mod.git_show(sha)
    assert "changed" in out
    assert "needle here" in out


def test_git_show_limited_to_path(tools_mod, monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        return "diff output"

    monkeypatch.setattr(tools_mod, "_run", fake_run)
    assert tools_mod.git_show("abc1234", path="a.py") == "diff output"
    assert seen["cmd"] == ["git", "show", "abc1234", "--", "a.py"]


def test_git_show_truncates(tools_mod, monkeypatch):
    monkeypatch.setattr(tools_mod, "_run", lambda cmd, **kwargs: "d" * 25)
    assert tools_mod.git_show("abc1234", max_bytes=10) == (
        "d" * 10 + "\n... (truncated to 10 bytes)"
    )


def test_git_show_rejects_empty_ref(tools_mod):
    with pytest.raises(ValueError, match="needs a ref"):
        tools_mod.git_show("")


def test_git_show_rejects_outside_path(tools_mod, workdir):
    with pytest.raises(ValueError, match="outside the repo"):
        tools_mod.git_show("abc1234", path="../x")


def test_git_blame_returns_author_for_lines(tools_mod, git_repo):
    out = tools_mod.git_blame("a.py", 1, 2)
    assert "Offline Test" in out
    assert "needle here" in out


def test_git_blame_rejects_bad_range(tools_mod, git_repo):
    with pytest.raises(ValueError, match="start at 1 or later"):
        tools_mod.git_blame("a.py", 0, 2)
    with pytest.raises(ValueError, match="start at 1 or later"):
        tools_mod.git_blame("a.py", 2, 1)


def test_git_blame_rejects_non_file(tools_mod, git_repo):
    with pytest.raises(ValueError, match="needs a file"):
        tools_mod.git_blame(".", 1, 2)


def test_git_restore_discards_worktree_changes(tools_mod, git_repo):
    _write(git_repo, "a.py", "mangled\n")
    assert tools_mod.git_restore("a.py") == "restored a.py from HEAD"
    assert (git_repo / "a.py").read_text(encoding="utf-8") == (
        'def hello():\n    return "needle here"\n'
    )


def test_git_restore_discards_staged_changes(tools_mod, git_repo):
    _write(git_repo, "a.py", "mangled\n")
    _git("add", "a.py")
    assert tools_mod.git_restore("a.py") == "restored a.py from HEAD"
    assert (git_repo / "a.py").read_text(encoding="utf-8") == (
        'def hello():\n    return "needle here"\n'
    )
    # The staged change to a.py is gone; the fixture's untracked files stay.
    assert "a.py" not in _git("status", "--short")


def test_git_restore_refuses_protected_path(tools_mod, git_repo):
    with pytest.raises(ValueError, match="refusing protected path"):
        tools_mod.git_restore(".github/workflows/ci.yml")
    with pytest.raises(ValueError, match="refusing protected path"):
        tools_mod.git_restore(".git/config")


def test_git_restore_refuses_outside_repo(tools_mod, git_repo):
    with pytest.raises(ValueError, match="outside the repo"):
        tools_mod.git_restore("../x.py")


def test_list_repo_files_is_in_builder_toolset(tools_mod, git_repo):
    names = [t.name for t in tools_mod.BUILD_TOOLS]
    assert "list_repo_files" in names
    out = tools_mod.list_repo_files()
    assert out.splitlines() == ["a.py", "b.py"]


def test_workflow_rpc_tools_are_in_builder_toolset(tools_mod):
    names = [t.name for t in tools_mod.BUILD_TOOLS]
    for name in ("commit_and_push", "git_show", "git_blame", "git_restore",
                 "list_repo_files"):
        assert name in names
    all_names = [t.name for t in tools_mod.ALL_TOOLS]
    for name in ("commit_and_push", "git_show", "git_blame", "git_restore",
                 "list_repo_files"):
        assert name in all_names
