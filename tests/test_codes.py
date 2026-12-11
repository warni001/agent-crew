"""Offline tests for the shared code registry (part 2).

One registry holds the failure reason codes, with one validation path. A code is never invented at
runtime: model outputs are validated against the set by
deterministic code, a value outside the set is rejected, and a
failure no code covers is `unclassified` — which never matches
anything, including another `unclassified`.
"""

import pytest

from crew import codes
from crew.codes import (
    EXCERPT_MAX_BYTES,
    UNCLASSIFIED,
    FailureSignature,
    bound_excerpt,
    classify,
    redact_secrets,
    validate,
)


def test_registry_has_one_canonical_label_per_meaning():
    """No duplicate names, no variant spellings: the registry keys
    are the canonical labels, and every code carries a one-line
    definition stating what counts and what does not."""
    assert len(codes.REGISTRY) == len(set(codes.REGISTRY))
    for name, entry in codes.REGISTRY.items():
        assert entry.name == name
        assert entry.definition.strip(), f"{name} has no definition"
        assert entry.gate, f"{name} has no gate"


def test_one_validation_path():
    """Only defined failure codes validate."""
    assert validate("tests_failed") is not None
    assert validate("tests_failed").name == "tests_failed"
    # A value outside the set is rejected — it does not enter the
    # registry and is not treated as a code.
    assert validate("test_failed") is None
    assert validate("TESTS_FAILED") is None
    assert validate("tests-failed") is None
    assert validate("") is None
    assert validate(None) is None


def test_classify_is_total():
    """Reason-code assignment is total: classify returns a defined
    code or `unclassified` for every input — never nothing, never
    an invented string."""
    assert classify("tests_failed") == "tests_failed"
    assert classify("no such code") == UNCLASSIFIED
    assert classify("install_dependency") == UNCLASSIFIED
    assert classify(None) == UNCLASSIFIED
    assert classify("") == UNCLASSIFIED


def test_unclassified_never_matches():
    """`unclassified` is the absence of a category, not a category:
    two unclassified failures could be completely different
    problems, so they must never match — including each other."""
    a = FailureSignature("builder", "tests/test_x.py::test_y", UNCLASSIFIED)
    b = FailureSignature("builder", "tests/test_x.py::test_y", UNCLASSIFIED)
    assert not a.matches(b)
    assert not a.matches(a)
    c = FailureSignature("builder", "tests/test_x.py::test_y", "tests_failed")
    assert not a.matches(c)
    assert not c.matches(a)


def test_signature_matching_is_structured():
    """The match key is (gate, target, code) only: same gate with a
    different target or reason code is a different failure, and raw
    model text, timestamps, run IDs and token counts are never part
    of it — they are not fields of the signature at all."""
    base = FailureSignature("builder", "tests/test_x.py::test_y", "tests_failed")
    assert base.matches(FailureSignature("builder", "tests/test_x.py::test_y", "tests_failed"))
    assert not base.matches(FailureSignature("builder", "tests/test_x.py::test_z", "tests_failed"))
    assert not base.matches(FailureSignature("builder", "tests/test_x.py::test_y", "tool_denied"))
    wrong_gate = FailureSignature("pr", base.target, base.code)
    assert wrong_gate.code == UNCLASSIFIED
    assert not base.matches(wrong_gate)
    assert not wrong_gate.matches(wrong_gate)
    assert {"gate", "target", "code"} <= set(vars(base))


def test_seed_code_sets_are_present():
    """The seed sets from the draft are the starting point: the plan
    gate, PR verification, builder, and reviewer."""
    for name in ("plan_no_files", "plan_off_scope", "plan_incomplete",
                 "no_pr", "pr_no_changes", "pr_ci_failed", "pr_conflicts",
                 "tests_failed", "tool_denied", "tool_missing",
                 "rate_limited", "model_error",
                 "review_findings_unresolved", "review_plan_fault"):
        assert validate(name) is not None, name


def test_no_edit_retarget_code_is_registered():
    """#446: the no-edit retarget failure is a defined code on the
    plan gate, so a signature built from it survives construction
    instead of collapsing to `unclassified`."""
    entry = validate("plan_no_edit_retarget")
    assert entry is not None and entry.gate == "plan"
    sig = FailureSignature("plan", "PR #43", "plan_no_edit_retarget")
    assert sig.code == "plan_no_edit_retarget"


@pytest.mark.parametrize("code", ["plan_unregistered", "PLAN_INCOMPLETE", None, []])
def test_invalid_signature_code_is_unclassified(code):
    first = FailureSignature("plan", "Files", code)
    second = FailureSignature("plan", "Files", code)
    assert (first.gate, first.target, first.code) == ("plan", "Files", UNCLASSIFIED)
    assert not first.matches(second)


def test_bound_excerpt_truncates_at_4kb():
    """Fail diagnostics carry the failing excerpt itself — bounded
    at 4 KB, truncated (not summarized)."""
    assert EXCERPT_MAX_BYTES == 4096
    long_text = "x" * 5000
    out = bound_excerpt(long_text)
    assert len(out.encode()) <= EXCERPT_MAX_BYTES
    assert out.endswith("…[truncated]")
    assert bound_excerpt("short") == "short"
    assert bound_excerpt("") == ""


def test_bound_excerpt_redacts_secrets():
    """The excerpt is secrets-redacted before it is recorded: a
    GitHub token, an Authorization header, or a signed-URL query
    value never lands in a run or stall record. (The fake token is
    built from parts so no token-like literal sits in the file —
    the repo hygiene test rejects one.)"""
    fake_token = "ghp_" + "a" * 36
    text = f"token {fake_token} and Authorization: Bearer secret-value"
    out = redact_secrets(text)
    assert fake_token not in out
    assert "secret-value" not in out
    assert "ghp_" not in out
    url = "https://example.blob.core.windows.net/x?sig=abc123&token=def456"
    out = bound_excerpt(url)
    assert "abc123" not in out and "def456" not in out
    # Redaction happens before truncation, so a secret past the
    # 4 KB boundary is still removed, not just cut off.
    assert fake_token not in bound_excerpt("y" * 5000 + " " + fake_token)
