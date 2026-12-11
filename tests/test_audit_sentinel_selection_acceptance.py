"""Auditor receives the real failing test, not the unparsed-failure sentinel (issue #471).

A failed pytest run with no parseable node ID records the sentinel
`pytest_failed_unparsed` alongside any named failures. The sentinel
sorts before any `tests/...` node, so the auditor was handed the
sentinel instead of the real failing test: no test source, no feature,
wrong `failing_test`.
"""

from crew import orchestration as flow, tools

SENTINEL = tools._UNPARSED_PYTEST_FAILURE
NAMED = "tests/test_x.py::test_x"


def _repo_with_test(monkeypatch, tmp_path):
    test_file = tmp_path / "tests" / "test_x.py"
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_x():\n    assert True\n", encoding="utf-8")
    features_dir = tmp_path / "tests" / "features"
    features_dir.mkdir(parents=True)
    (features_dir / "x.feature").write_text("Feature: X\n  Scenario: A\n", encoding="utf-8")
    monkeypatch.setattr(tools, "_inside_repo", lambda p: tmp_path / p)
    monkeypatch.setattr(tools, "_repo_root", lambda: tmp_path)


def test_named_failure_beats_sentinel_for_audit_evidence(monkeypatch, tmp_path):
    """Given a named failing test plus the sentinel, the auditor gets
    the named node, its source, and its feature."""
    _repo_with_test(monkeypatch, tmp_path)
    test_source, feature_content, _ = flow._audit_evidence_files({NAMED, SENTINEL})
    assert test_source == "def test_x():\n    assert True\n"
    assert feature_content.startswith("# x.feature\n")
    assert flow._preferred_feature_name({NAMED, SENTINEL}) == "x.feature"
    assert flow._failing_test_node({NAMED, SENTINEL}) == NAMED


def test_sentinel_only_still_records_the_failure(monkeypatch, tmp_path):
    """Given only the sentinel, the failure is recorded as unparsed,
    not dropped: the audit still names it as the failing test."""
    _repo_with_test(monkeypatch, tmp_path)
    test_source, _, _ = flow._audit_evidence_files({SENTINEL})
    assert test_source == ""
    assert flow._preferred_feature_name({SENTINEL}) is None
    assert flow._failing_test_node({SENTINEL}) == SENTINEL


def test_failing_test_node_prefers_first_named_alphabetically():
    assert flow._failing_test_node(
        {"tests/test_b.py::test_b", "tests/test_a.py::test_a", SENTINEL}
    ) == "tests/test_a.py::test_a"
    assert flow._failing_test_node(set()) == ""
