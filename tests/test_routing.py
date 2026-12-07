"""Tool-denial diagnostics and sandbox grant wiring, offline."""

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from conftest import null_audit
from crew import orchestration as flow, tools
from crew.config import CrewConfig
from crew.ledger import Ledger
from test_sequential import FakeAgent, _pair_response, _text_response, _tool_response


def test_audit_evidence_files_reads_test_source_and_features(monkeypatch, tmp_path):
    test_file = tmp_path / "tests" / "test_x.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_x():\n    assert True\n", encoding="utf-8")
    features_dir = tmp_path / "tests" / "features"
    features_dir.mkdir(parents=True)
    (features_dir / "plan_gate.feature").write_text(
        "Feature: Plan gate\n  Scenario: A\n", encoding="utf-8"
    )
    monkeypatch.setattr(tools, "_inside_repo", lambda p: tmp_path / p)
    monkeypatch.setattr(tools, "_repo_root", lambda: tmp_path)
    test_source, feature_content = flow._audit_evidence_files(
        {"tests/test_x.py::test_x"}
    )
    assert test_source == "def test_x():\n    assert True\n"
    assert "# plan_gate.feature\n" in feature_content
    assert "Feature: Plan gate" in feature_content


def test_audit_evidence_files_empty_when_nothing_readable(monkeypatch, tmp_path):
    monkeypatch.setattr(tools, "_inside_repo", lambda p: tmp_path / p)
    monkeypatch.setattr(tools, "_repo_root", lambda: tmp_path)
    test_source, feature_content = flow._audit_evidence_files(
        {"tests/test_missing.py::test_y"}
    )
    assert test_source == ""
    assert feature_content == ""


def test_audit_evidence_files_bounds_test_source(monkeypatch, tmp_path):
    test_file = tmp_path / "tests" / "test_big.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("x" * 25_000, encoding="utf-8")
    monkeypatch.setattr(tools, "_inside_repo", lambda p: tmp_path / p)
    monkeypatch.setattr(tools, "_repo_root", lambda: tmp_path)
    test_source, _ = flow._audit_evidence_files({"tests/test_big.py::test_big"})
    assert len(test_source) <= 20_000 + len("\n... (truncated to 20000 characters)")
    assert test_source.endswith("... (truncated to 20000 characters)")


def test_audit_evidence_files_marks_feature_truncation(monkeypatch, tmp_path):
    features_dir = tmp_path / "tests" / "features"
    features_dir.mkdir(parents=True)
    (features_dir / "big.feature").write_text("Feature: Big\n" + "x" * 25_000, encoding="utf-8")
    monkeypatch.setattr(tools, "_inside_repo", lambda p: tmp_path / p)
    monkeypatch.setattr(tools, "_repo_root", lambda: tmp_path)
    _, feature_content = flow._audit_evidence_files(set())
    assert feature_content.startswith("# big.feature\n")
    assert feature_content.endswith("... (truncated to 20000 characters)")


def _pytest_error_response(tool_name="run_pytest", error=None):
    """A builder turn whose pytest tool call failed as a function
    error — the #338 shape: pytest exits 1, the framework surfaces
    it as 'Error: Function failed', and the error text happens to
    contain a tool-missing trigger word ('Unknown')."""
    from agent_framework import AgentResponse, Content, Message
    error = error or (
        "Error: Function failed. Exception: /usr/local/bin/python -m pytest "
        "failed (exit 1): ValueError: Unknown role: 'auditor'"
    )
    return AgentResponse(
        messages=[
            Message(role="assistant", contents=[
                Content.from_function_call(call_id="call_1", name=tool_name, arguments="{}"),
            ]),
            Message(role="tool", contents=[
                Content.from_function_result(call_id="call_1", result=error),
            ]),
            Message(role="assistant", contents=[Content.from_text("pytest failed")]),
        ],
        response_id="resp-pytest-err",
    )


def _run_builder_once_outcome(monkeypatch, tmp_path, response, failures):
    import logging
    from crew.ledger import Ledger
    config = CrewConfig(ledger_path=str(tmp_path / "ledger.jsonl"), deadline_iso="2099-01-01T00:00:00Z")
    Ledger(config.ledger_path)
    review = flow.ReviewAttempt("crew/task-1", issue_number=341)
    agent = Mock(run=AsyncMock(return_value=response))
    failures_set = set(failures)
    _, outcome, _, signature = asyncio.run(
        flow._run_builder_once(agent, None, [], config, review, logging.getLogger("test"),
                               failures=failures_set)
    )
    return outcome, signature


def test_run_pytest_tool_error_signs_failing_tests(monkeypatch, tmp_path):
    """A run_pytest failure whose error text matches the tool-missing
    pattern is a test failure, not a missing tool: the signature
    carries the failing test nodes, not the tool name."""
    outcome, signature = _run_builder_once_outcome(
        monkeypatch, tmp_path,
        _pytest_error_response(),
        {"tests/test_roles.py::test_auditor"},
    )
    assert outcome == "test_failures"
    assert signature.gate == "builder"
    assert signature.target == "tests/test_roles.py::test_auditor"
    assert signature.code == "tests_failed"


def test_run_pytest_failures_on_different_tests_do_not_match(monkeypatch, tmp_path):
    """Two run_pytest failures on different tests do not match — no
    loop — even though both surfaced as the same tool error."""
    _, first = _run_builder_once_outcome(
        monkeypatch, tmp_path, _pytest_error_response(),
        {"tests/test_roles.py::test_auditor"},
    )
    _, second = _run_builder_once_outcome(
        monkeypatch, tmp_path, _pytest_error_response(),
        {"tests/test_main_loop.py::test_loop"},
    )
    assert not first.matches(second)


def test_run_pytest_failures_on_same_tests_match(monkeypatch, tmp_path):
    """Two run_pytest failures on the same tests do match — a real
    loop."""
    _, first = _run_builder_once_outcome(
        monkeypatch, tmp_path, _pytest_error_response(),
        {"tests/test_roles.py::test_auditor"},
    )
    _, second = _run_builder_once_outcome(
        monkeypatch, tmp_path, _pytest_error_response(),
        {"tests/test_roles.py::test_auditor"},
    )
    assert first.matches(second)


def test_non_pytest_tool_missing_keeps_tool_name(monkeypatch, tmp_path):
    """A genuinely missing tool still signs with the tool name —
    the reclassification is only for run_pytest with failing tests."""
    outcome, signature = _run_builder_once_outcome(
        monkeypatch, tmp_path,
        _pytest_error_response(
            tool_name="run_shell",
            error="Error: Function run_shell is not available in this agent's tool set",
        ),
        {"tests/test_roles.py::test_auditor"},
    )
    assert outcome == "tool_missing"
    assert signature.target == "run_shell"
    assert signature.code == "tool_missing"


def _reviewer_handoff_text(monkeypatch, tmp_path, issue_number):
    from crew.ledger import Ledger
    config = CrewConfig(ledger_path=str(tmp_path / "ledger.jsonl"), deadline_iso="2099-01-01T00:00:00Z")
    Ledger(config.ledger_path)
    review = flow.ReviewAttempt("crew/task-1", issue_number=issue_number)
    review.target = tools.TaskPR("crew/task-1", 42, "a" * 40)
    seen = {}

    async def run(messages=None, session=None):
        seen["messages"] = messages
        return _text_response("reviewed")

    agent = Mock(run=run)
    asyncio.run(flow._run_reviewer(agent, [], None, review, config, []))
    return "\n".join(
        str(c) for m in seen["messages"] for c in (m.contents or [])
    )


def test_reviewer_handoff_carries_issue_number(monkeypatch, tmp_path):
    text = _reviewer_handoff_text(monkeypatch, tmp_path, 356)
    assert "Source issue: #356" in text
    assert "Review only PR #42" in text


def test_reviewer_handoff_omits_issue_number_when_none(monkeypatch, tmp_path):
    text = _reviewer_handoff_text(monkeypatch, tmp_path, None)
    assert "Source issue" not in text
    assert "Review only PR #42" in text
def _plan(text="Do the task.", grants=None, question=None):
    plan = f'Files: ["crew/tools.py"]\n{text}'
    if grants is not None:
        plan += f"\nGrants: {grants!r}".replace("'", '"')
    if question is not None:
        plan += (f"\nQuestion: {question}\n"
                 "Options: do it; skip it\n"
                 "Recommendation: do it, because it is the task")
    return plan


def _blocked_response(text="builder was blocked"):
    blocked = Mock()
    blocked.type = "function_result"
    blocked.call_id = "call-1"
    blocked.result = "Command rejected by policy: node is not allowed"
    call = Mock()
    call.type = "function_call"
    call.call_id = "call-1"
    call.name = "run_shell"
    call.arguments = "node --version"
    response = _tool_response(text)
    response.messages[0].contents = [call, blocked]
    return response


def _roles(planner, builder, reviewer=None, merger=None, opener=None):
    class Roles(dict):
        open_builder = staticmethod(opener or _no_opener)
    return Roles(planner=planner, builder=builder,
                 reviewer=reviewer or FakeAgent([_text_response("no review")]),
                 merger=merger or FakeAgent([_text_response("left open")]))


@asynccontextmanager
async def _no_opener(config, task_branch, grants=None):
    yield


def _approve(ledger, target):
    async def approve(**kwargs):
        assert tools._review_context.get().target == target
        ledger.record("review_sign_off", pr_number=target.number, head_sha=target.head, verdict="approved")
        return _text_response("approved")
    return approve


def test_replan_updates_grants_in_open_sandbox(monkeypatch, tmp_path):
    branch, head = "crew/task-278", "a" * 40
    target = tools.TaskPR(branch, 42, head)
    granted = []

    @asynccontextmanager
    async def opener(config, task_branch, grants=None):
        granted.append(("open", list(grants or [])))
        class FakeWorker:
            def check(self):
                return None

            async def call(self, name, args):
                if "patterns" in args:
                    granted.append((name, args["patterns"]))
                return {"ok": True, "text": "a" * 40}
        flow._ACTIVE.set(FakeWorker())
        try:
            yield
        finally:
            flow._ACTIVE.set(None)

    planner = FakeAgent([
        _pair_response(_plan()),
        _pair_response(_plan("Do it differently.", grants=["npm_install"])),
    ])
    builder = FakeAgent([_blocked_response(), _tool_response("pushed PR #42")])
    ledger = Ledger(tmp_path / "ledger.jsonl")
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso="2099-01-01T00:00:00Z")
    review = flow.ReviewAttempt(branch)
    roles = _roles(planner, builder, reviewer=Mock(run=_approve(ledger, target)), opener=opener)
    monkeypatch.setattr(flow, "_verify_builder_pr", Mock(return_value=target))
    monkeypatch.setattr(flow, "_wait_for_checks", AsyncMock(return_value=[]))
    monkeypatch.setattr(tools.TaskPR, "verify", Mock())
    outputs = asyncio.run(flow.run_task(roles, "[prepare] Do the task", config, review=review,
                                        audit=null_audit))
    assert "left open" in str(outputs[-1])
    assert len(builder.calls) == 2
    assert ("set_grants", [r"^npm (install|ci)\b"]) in granted
    assert any(t[0] == "builder" and t[1] == "planner" and "tool_blocked" in t[2]
               for t in review.transitions)


def _denied_response(name, arguments, result, call_id="call-1"):
    """A builder response whose one tool call was denied by the shell policy (#298)."""
    call = Mock()
    call.type = "function_call"
    call.call_id = call_id
    call.name = name
    call.arguments = arguments
    denied = Mock()
    denied.type = "function_result"
    denied.call_id = call_id
    denied.result = result
    response = _tool_response("builder was blocked")
    response.messages[0].contents = [call, denied]
    return response


def test_tool_blocked_names_denied_shell_command():
    """#298: a run_shell denial names the exact command in the detail."""
    response = _denied_response(
        "run_shell",
        '{"command": "grep -r \'TODO\' crew"}',
        "Command rejected by policy: command does not match allowlist",
    )
    name, detail = flow._tool_blocked(response)
    assert name == "run_shell"
    assert "denied command: grep -r 'TODO' crew" in detail
    assert "Command rejected by policy: command does not match allowlist" in detail


def test_tool_blocked_extracts_command_from_dict_repr_args():
    """#298: the command is extracted when arguments arrive as a Python-literal dict."""
    response = _denied_response(
        "run_shell",
        "{'command': 'node --version'}",
        "Command rejected by policy: command does not match allowlist",
    )
    name, detail = flow._tool_blocked(response)
    assert name == "run_shell"
    assert "denied command: node --version" in detail


def test_tool_blocked_ignores_marker_quoted_in_read_file_result():
    """#289/#363: a read_file result quoting the marker is file content, not a denial.

    The marker sits in orchestration.py's own source, so reading
    that file returns content containing it. The detector must not
    sign a tool denial for it.
    """
    response = _denied_response(
        "read_file",
        '{"path": "crew/orchestration.py"}',
        '    result containing "Command rejected by policy: ...". The denial\n',
    )
    assert flow._tool_blocked(response) is None


def test_tool_blocked_ignores_marker_quoted_in_git_diff_result():
    """#363: a git_diff result quoting the marker is diff text, not a denial."""
    response = _denied_response(
        "git_diff",
        '{"path": "crew/orchestration.py"}',
        'diff --git a/crew/orchestration.py b/crew/orchestration.py\n'
        '    result containing "Command rejected by policy: ...". The denial\n',
    )
    assert flow._tool_blocked(response) is None


def test_tool_blocked_ignores_marker_in_successful_shell_output():
    """#363: a run_shell result quoting the marker mid-output is not a denial.

    An allowed `git diff` through run_shell returns diff text; when
    the diff quotes the marker, the result must not trip the
    detector. Only a result that IS the denial counts.
    """
    response = _denied_response(
        "run_shell",
        '{"command": "git diff -- crew/orchestration.py"}',
        'diff --git a/crew/orchestration.py b/crew/orchestration.py\n'
        '    result containing "Command rejected by policy: ...". The denial\n',
    )
    assert flow._tool_blocked(response) is None


def test_tool_blocked_detail_stays_bounded_and_redacted():
    """#298: a long raw result is bounded at 4 KB and secrets-redacted."""
    secret = "ghp_" + "x" * 36
    long_result = "Command rejected by policy: " + secret + " " + "x" * 10_000
    response = _denied_response(
        "run_shell",
        '{"command": "grep -r foo crew"}',
        long_result,
    )
    _, detail = flow._tool_blocked(response)
    assert "denied command: grep -r foo crew" in detail
    assert "…[truncated]" in detail
    assert secret not in detail
    assert "<redacted>" in detail
    # The whole detail is bounded at 4 KB (the reason is raw text
    # from the result and can quote the denied command, so it is
    # bounded and redacted with the rest, not just the excerpt).
    assert len(detail.encode("utf-8")) <= 4096
