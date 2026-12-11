"""Audit evidence from the worker snapshot; repairs count toward the attempt cap (issue #451).

The audit turn must judge the failing test against the behavior from the
worker snapshot that actually failed — the sandbox checkout — not the
controller checkout, which a preservation push does not refresh. And
"three attempts" counts every builder invocation: the first attempt,
audit-retries, and repairs, enforced before invoking.
"""

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock

import pytest

from conftest import null_audit, prescribing_audit
from crew import orchestration as flow, sandbox, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_routing import _approve, _plan, _roles
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response

WORKER_SHA = "b" * 40


def _roles_with_merger(planner, builder, *, reviewer):
    reply = _text_response("Prepare complete.")
    reply.messages[-1].author_name = "merger"
    return _roles(planner, builder, reviewer=reviewer, merger=FakeAgent([reply], name="merger"))


def _record_comments():
    """Build a comment-post recorder; return (posted bodies, record callable)."""
    posted: list[str] = []

    def record(repo, issue_number, body):
        posted.append(body)
        return f"https://github.com/{repo}/issues/{issue_number}#issuecomment-1"

    return posted, record


def _request_changes(ledger, target, notes, issue_number):
    async def review_pr(messages, *, session):
        ledger.record("review_sign_off", pr_number=target.number, head_sha=target.head,
                      verdict="changes_requested", notes=notes, fault_target="build",
                      issue_number=issue_number)
        return _text_response(f"changes_requested at {target.head}")

    return review_pr


def test_audit_evidence_reads_worker_snapshot_not_controller_checkout(monkeypatch, tmp_path):
    """The mismatch, verified first: the controller checkout is stale
    (it never pulled the worker's tree), so evidence read from it is
    the old code — the audit must read the preserved worker snapshot
    instead, when a snapshot ref is given."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("def test_x():\n    assert True  # stale\n", encoding="utf-8")
    (tmp_path / "crew").mkdir()
    (tmp_path / "crew" / "tools.py").write_text("# stale implementation\n", encoding="utf-8")
    (tmp_path / "crew" / "roles.py").write_text("# stale roles\n", encoding="utf-8")
    features = tmp_path / "tests" / "features"
    features.mkdir()
    (features / "x.feature").write_text("Feature: X stale\n  Scenario: stale\n", encoding="utf-8")
    monkeypatch.setattr(tools, "_inside_repo", lambda p: tmp_path / p)
    monkeypatch.setattr(tools, "_repo_root", lambda: tmp_path)
    snapshot = {
        "tests/test_x.py": "def test_x():\n    assert False  # worker\n",
        "crew/tools.py": "# worker implementation\n",
        # The plan helper's verified read puts crew/roles.py on the
        # first Files line, so that is the implementation file the
        # audit reads; it comes from the snapshot too.
        "crew/roles.py": "# worker roles\n",
        "tests/features/x.feature": "Feature: X worker\n  Scenario: worker\n",
    }

    def fake_run(cmd, *args, **kwargs):
        if cmd[:2] == ["git", "show"]:
            ref, path = cmd[2].split(":", 1)
            assert ref == WORKER_SHA
            return snapshot[path]
        if cmd[:2] == ["git", "ls-tree"]:
            return "\n".join(sorted(p for p in snapshot if p.startswith("tests/features/")))
        raise AssertionError(f"unexpected git call: {cmd}")

    monkeypatch.setattr(tools, "_run", fake_run)
    # Without a snapshot ref the stale checkout is all there is.
    stale_source, stale_features, stale_impl = flow._audit_evidence_files(
        {"tests/test_x.py::test_x"}, 'Files: ["crew/tools.py"]',
    )
    assert "# stale" in stale_source
    assert "# stale implementation" in stale_impl
    assert "Feature: X stale" in stale_features
    # With the worker snapshot ref, the audit sees the failing tree.
    test_source, feature_content, implementation_source = flow._audit_evidence_files(
        {"tests/test_x.py::test_x"}, 'Files: ["crew/tools.py"]', snapshot_ref=WORKER_SHA,
    )
    assert test_source == snapshot["tests/test_x.py"]
    assert implementation_source == "# crew/tools.py\n" + snapshot["crew/tools.py"]
    assert "Feature: X worker" in feature_content
    assert "# stale" not in test_source
    assert "# stale implementation" not in implementation_source


def test_audit_evidence_prefers_feature_for_failing_test_module(monkeypatch, tmp_path):
    """The relevant scenario must arrive: the feature file for the
    failing test's module goes first, instead of a bounded prefix of
    all feature files in alphabetical order cutting it off."""
    test_file = tmp_path / "tests" / "test_foo_acceptance.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_foo():\n    assert True\n", encoding="utf-8")
    features = tmp_path / "tests" / "features"
    features.mkdir(parents=True)
    (features / "aaa.feature").write_text("Feature: Aaa\n" + "x" * 25_000, encoding="utf-8")
    (features / "foo.feature").write_text(
        "Feature: Foo\n  Scenario: the failing one\n", encoding="utf-8"
    )
    monkeypatch.setattr(tools, "_inside_repo", lambda p: tmp_path / p)
    monkeypatch.setattr(tools, "_repo_root", lambda: tmp_path)
    _, feature_content, _ = flow._audit_evidence_files({"tests/test_foo_acceptance.py::test_foo"})
    assert feature_content.startswith("# foo.feature\n")
    assert "Scenario: the failing one" in feature_content


def test_audit_runs_on_worker_snapshot_when_controller_has_not_pulled(monkeypatch, tmp_path):
    """Acceptance scenario 1, end to end: the builder fails in the
    sandbox, the controller checkout still holds the old files, and
    the auditor nevertheless sees the failing node and changed code
    from the preserved worker snapshot."""
    branch = "crew/task-451"
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_x.py").write_text("def test_x():\n    assert True  # stale\n", encoding="utf-8")
    (tmp_path / "crew").mkdir()
    (tmp_path / "crew" / "tools.py").write_text("# stale implementation\n", encoding="utf-8")
    features = tmp_path / "tests" / "features"
    features.mkdir()
    (features / "x.feature").write_text("Feature: X stale\n  Scenario: stale\n", encoding="utf-8")
    monkeypatch.setattr(tools, "_inside_repo", lambda p: tmp_path / p)
    monkeypatch.setattr(tools, "_repo_root", lambda: tmp_path)
    snapshot = {
        "tests/test_x.py": "def test_x():\n    assert False  # worker\n",
        "crew/tools.py": "# worker implementation\n",
        # The plan helper's verified read puts crew/roles.py on the
        # first Files line, so that is the implementation file the
        # audit reads; it comes from the snapshot too.
        "crew/roles.py": "# worker roles\n",
        "tests/features/x.feature": "Feature: X worker\n  Scenario: worker\n",
    }
    pytest_output = (
        "=== short test summary info ===\n"
        "FAILED tests/test_x.py::test_x - AssertionError\n"
    )

    def fake_run(cmd, *args, **kwargs):
        if cmd[1:] == ["-m", "pytest", "-q"]:
            raise tools._CommandFailed("pytest failed", pytest_output)
        if cmd[:2] == ["git", "fetch"]:
            return ""
        if cmd[:3] == ["git", "cat-file", "-e"]:
            # The snapshot fetch checks the worker head's objects are
            # present before trusting the SHA: they are, in this fake.
            assert cmd[3] == WORKER_SHA
            return ""
        if cmd[:2] == ["git", "rev-parse"]:
            return WORKER_SHA
        if cmd[:2] == ["git", "show"]:
            ref, path = cmd[2].split(":", 1)
            assert ref == WORKER_SHA
            return snapshot[path]
        if cmd[:2] == ["git", "ls-tree"]:
            return "\n".join(sorted(p for p in snapshot if p.startswith("tests/features/")))
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(tools, "_run", fake_run)

    class StubWorker:
        def check(self):
            return None

        async def preserve(self, task_branch):
            assert task_branch == branch
            return dict(branch=task_branch, head_sha=WORKER_SHA, outcome="pushed")

        async def call(self, name, kwargs, *, timeout=320):
            if name == "status":
                return dict(ok=True, text=WORKER_SHA)
            raise AssertionError(f"unexpected worker call: {name}")

    worker = StubWorker()

    @asynccontextmanager
    async def opener(config, task_branch):
        marker = sandbox._ACTIVE.set(worker)
        try:
            yield worker
        finally:
            sandbox._ACTIVE.reset(marker)

    class FailingBuilder(FakeAgent):
        async def run(self, messages, *, session, **kwargs):
            self.calls.append(list(messages))
            self.sessions.append(session)
            with pytest.raises(tools._CommandFailed):
                tools.run_pytest()
            return _tool_response("no PR yet")

    question = _pair_response(_plan(
        "Do it differently.",
        question="Should we keep fixing the remaining failures?",
    ))
    planner = FakeAgent([_pair_response(_plan()), question])
    builder = FailingBuilder([])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch, 451)
    target = tools.TaskPR(branch, 42, "a" * 40)
    roles = _roles(planner, builder, reviewer=Mock(run=_approve(ledger, target)), opener=opener)
    audit = AsyncMock(side_effect=prescribing_audit(change="fix the test", owner="test"))
    with pytest.raises(flow.TaskStalled) as stalled:
        asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review, audit=audit))
    assert stalled.value.reason == "planner_question"
    assert audit.await_count == 1
    kwargs = audit.call_args.kwargs
    assert kwargs["failing_test"] == "tests/test_x.py::test_x"
    assert kwargs["test_source"] == snapshot["tests/test_x.py"]
    assert kwargs["implementation_source"] == "# crew/roles.py\n" + snapshot["crew/roles.py"]
    assert "Feature: X worker" in kwargs["feature_content"]
    assert "# stale" not in kwargs["test_source"]
    assert "# stale roles" not in kwargs["implementation_source"]


def test_null_audit_stalls_instead_of_replanning(monkeypatch, tmp_path):
    """Insufficient evidence: the auditor returned null, so there is
    no prescription to re-plan from — the run stalls instead of
    permitting another build on the failure evidence alone."""
    branch, head = "crew/task-451", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan())])
    builder = FakeAgent([_tool_response("no PR yet")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch, 451)
    roles = _roles_with_merger(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(side_effect=[flow.BuilderPRNotReady("no open task PR")]))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    posted, record = _record_comments()
    audit = AsyncMock(side_effect=null_audit)
    with pytest.raises(flow.TaskStalled) as stalled:
        asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review,
                                  audit=audit, comment=record))
    assert stalled.value.reason == "builder_no_pr"
    assert "no prescription" in str(stalled.value) or "insufficient evidence" in str(stalled.value)
    assert audit.await_count == 1
    assert len(builder.calls) == 1
    assert len(posted) == 1  # only the first plan; no amended plan, no second build


def test_throttle_skips_audit_and_stalls(monkeypatch, tmp_path):
    """Transient service failure: a 429 is not a test to audit — the
    run stalls without spending an audit call or a planner re-plan."""
    branch, head = "crew/task-451", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([_pair_response(_plan())])

    class ThrottledBuilder(FakeAgent):
        async def run(self, messages, *, session, **kwargs):
            self.calls.append(list(messages))
            self.sessions.append(session)
            raise RuntimeError("429 Too Many Requests: rate limited")

    builder = ThrottledBuilder([])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch, 451)
    roles = _roles_with_merger(planner, builder, reviewer=Mock(run=_approve(ledger, target)))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    audit = AsyncMock(side_effect=prescribing_audit(change="fix the test", owner="test"))
    with pytest.raises(flow.TaskStalled) as stalled:
        asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review, audit=audit))
    assert stalled.value.reason == "builder_failed"
    assert "rate_limited" in str(stalled.value)
    assert audit.await_count == 0
    assert len(builder.calls) == 1


def test_repair_counts_toward_attempt_cap(monkeypatch, tmp_path):
    """Acceptance scenario 2: the documented cap is three builder
    invocations, repairs included. The first attempt fails, the
    retry delivers a PR, the reviewer requests changes, and the
    repair is the third invocation — so the builder run the
    post-repair re-plan would need is refused as over the cap."""
    branch, head = "crew/task-451", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    planner = FakeAgent([
        _pair_response(_plan()),
        _pair_response(_plan("Do it differently.")),
        _pair_response(_plan("Do it a third way.")),
    ])
    builder = FakeAgent([
        _tool_response("no PR yet"),
        _tool_response("pushed PR #42"),
        _text_response("repair done, no tool calls"),
    ])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch, 451)
    roles = _roles_with_merger(
        planner, builder, reviewer=Mock(run=_request_changes(ledger, target, "Fix the missing assertion", 451)),
    )
    monkeypatch.setattr(flow, "_verify_builder_pr",
                        Mock(side_effect=[flow.BuilderPRNotReady("no open task PR"), target]))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    posted, record = _record_comments()
    audit = AsyncMock(side_effect=prescribing_audit(change="fix the test", owner="test"))
    with pytest.raises(flow.TaskStalled) as stalled:
        asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review,
                                  audit=audit, comment=record))
    assert stalled.value.reason == "builder_failed"
    assert "cap" in str(stalled.value).lower()
    # Three builder invocations exactly — attempt, retry, repair — and
    # no fourth: the post-repair re-plan's builder run was refused.
    assert len(builder.calls) == 3
    assert audit.await_count == 1  # only the first failure was audited
    # Four comments: first plan, prescription, amended plan after
    # audit, amended plan after repair failure. The fourth builder
    # attempt the last plan precedes never ran.
    assert len(posted) == 4
    assert posted[-1].startswith("## Plan 3 — amended plan after repair failure")
