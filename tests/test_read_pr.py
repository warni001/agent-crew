"""read_pr must return a PR's title, description, and diff.

Regression (Nov 21, 2026): the reviewer put changes_requested on
every open PR asking for the PR description to be provided for
verification — it had no tool that returns a PR's description or
diff (read_repo_file reads repo files, pr_checks reports CI only),
so it could never verify a PR and never approve one. `gh` is not
in run_shell's allowlist, so the fix is a dedicated tool,
following pr_checks.
"""

from __future__ import annotations

import json
from unittest import mock

import pytest

from conftest import require_crew


def _fake_run(monkeypatch, calls, outputs):
    """Mock subprocess.Popen: pop one stdout per call, in order."""
    def fake_run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        result = mock.Mock()
        result.returncode = 0
        result.communicate.return_value = (outputs.pop(0), "")
        return result

    monkeypatch.setattr("subprocess.Popen", fake_run)


def test_read_pr_returns_title_body_and_diff(monkeypatch):
    tools_mod = require_crew("tools")
    calls: list[list[str]] = []
    _fake_run(monkeypatch, calls, [
        json.dumps(dict(title="Fix X", body="The change does Y.",
                        baseRefOid="b" * 40, headRefOid="a" * 40)),
        "diff --git a/crew/x.py b/crew/x.py\n+fixed",
    ])
    out = tools_mod.read_pr("warni001/agent-crew", 35)
    assert calls == [
        [
            "gh", "pr", "view", "35", "--repo", "warni001/agent-crew",
            "--json", "title,body,baseRefOid,headRefOid",
        ],
        ["gh", "api", "--hostname", "github.com", "-H", "Accept: application/vnd.github.diff",
         f"repos/warni001/agent-crew/compare/{'b' * 40}...{'a' * 40}"],
    ]
    assert f"Head SHA: {'a' * 40}" in out
    assert "Title: Fix X" in out
    assert "The change does Y." in out
    assert "Diff:" in out
    assert "+fixed" in out


def test_read_pr_refuses_other_repos(monkeypatch):
    tools_mod = require_crew("tools")
    calls: list[list[str]] = []
    _fake_run(monkeypatch, calls, ["", ""])
    try:
        tools_mod.read_pr("someone-else/other-repo", 1)
    except ValueError as exc:
        assert "scope lock" in str(exc)
    else:  # pragma: no cover - the call must raise
        raise AssertionError("read_pr did not refuse the other repo")
    assert calls == []


def test_read_pr_is_in_reviewer_toolset():
    """The reviewer is the one that needs to read a PR; the builder
    and merger already know the change or only check the sign-off."""
    tools_mod = require_crew("tools")
    names = [t.name for t in tools_mod.REVIEW_TOOLS]
    assert "read_pr" in names
    all_names = [t.name for t in tools_mod.ALL_TOOLS]
    assert "read_pr" in all_names


def test_read_issue_returns_title_body_state_labels_and_comments(monkeypatch):
    tools_mod = require_crew("tools")
    calls: list[list[str]] = []
    _fake_run(monkeypatch, calls, [
        json.dumps(dict(
            title="Spike pytest-bdd on the next crew task",
            body="Point: ...\n\nAcceptance criteria: ...",
            state="CLOSED",
            labels=[{"name": "crew-task"}],
            comments=[
                {"author": {"login": "muse-code-agent"},
                 "body": "Recommendation: adopt narrowly."},
            ],
        )),
    ])
    out = tools_mod.read_issue("warni001/agent-crew", 318)
    assert calls == [
        [
            "gh", "issue", "view", "318", "--repo", "warni001/agent-crew",
            "--json", "title,body,state,labels,comments",
        ],
    ]
    assert "Title: Spike pytest-bdd on the next crew task" in out
    assert "State: CLOSED" in out
    assert "Labels: crew-task" in out
    assert "Point: ..." in out
    assert "Comment by muse-code-agent:" in out
    assert "Recommendation: adopt narrowly." in out


def test_read_issue_refuses_other_repos(monkeypatch):
    tools_mod = require_crew("tools")
    calls: list[list[str]] = []
    _fake_run(monkeypatch, calls, [""])
    try:
        tools_mod.read_issue("someone-else/other-repo", 1)
    except ValueError as exc:
        assert "scope lock" in str(exc)
    else:  # pragma: no cover - the call must raise
        raise AssertionError("read_issue did not refuse the other repo")
    assert calls == []


def test_read_issue_rejects_non_positive_number(monkeypatch):
    tools_mod = require_crew("tools")
    calls: list[list[str]] = []
    _fake_run(monkeypatch, calls, [""])
    with pytest.raises(ValueError, match="positive integer"):
        tools_mod.read_issue("warni001/agent-crew", 0)
    assert calls == []


def test_read_issue_truncates_long_content(monkeypatch):
    tools_mod = require_crew("tools")
    calls: list[list[str]] = []
    _fake_run(monkeypatch, calls, [
        json.dumps(dict(
            title="Long issue",
            body="x" * 25_000,
            state="OPEN",
            labels=[],
            comments=[],
        )),
    ])
    out = tools_mod.read_issue("warni001/agent-crew", 1)
    assert "[truncated: issue content exceeds the 20KB read bound]" in out
    assert len(out) <= 20_000 + len("\n\n[truncated: issue content exceeds the 20KB read bound]")


def test_read_issue_is_in_builder_toolset():
    """The builder is the one that reads another issue's decision
    (the #322 fix); the reviewer reads PRs, not issues."""
    tools_mod = require_crew("tools")
    names = [t.name for t in tools_mod.BUILD_TOOLS]
    assert "read_issue" in names
    all_names = [t.name for t in tools_mod.ALL_TOOLS]
    assert "read_issue" in all_names
