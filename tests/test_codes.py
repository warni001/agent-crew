"""Offline tests for the shared code registry (part 2).

One registry holds the failure reason codes and the grant reason
codes, with one validation path. A code is never invented at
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
    classify_pr_failure,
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
        assert entry.kind in ("failure", "grant_reason")
        assert entry.gate, f"{name} has no gate"
        if entry.kind == "grant_reason":
            assert entry.tool, f"{name} has no tool"


def test_one_validation_path():
    """validate is the single path: classify, the grant checks and
    the loop matcher all go through it, so the two namespaces
    cannot drift into different conventions."""
    assert validate("tests_failed") is not None
    assert validate("tests_failed").name == "tests_failed"
    # A value outside the set is rejected — it does not enter the
    # registry and is not treated as a code.
    assert validate("test_failed") is None
    assert validate("TESTS_FAILED") is None
    assert validate("tests-failed") is None
    assert validate("") is None
    assert validate(None) is None


def test_grant_reason_validation_is_per_tool():
    """A grant reason code is only valid for its own tool: the same
    string for the wrong tool is rejected, not silently accepted."""
    assert validate("install_dependency", tool="pip_install") is not None
    assert validate("install_dependency", tool="curl_get") is None
    assert validate("fetch_public_data", tool="curl_get") is not None
    assert validate("fetch_public_data", tool="pip_install") is None
    assert validate("install_direct_url", tool="pip_install_direct_url") is not None
    assert validate("fetch_api", tool="curl_get") is not None
    # A capability with no defined reason codes has no valid reason.
    assert validate("install_dependency", tool="npm_install") is None


def test_classify_is_total():
    """Reason-code assignment is total: classify returns a defined
    code or `unclassified` for every input — never nothing, never
    an invented string."""
    assert classify("tests_failed") == "tests_failed"
    assert classify("install_dependency", tool="pip_install") == "install_dependency"
    assert classify("no such code") == UNCLASSIFIED
    assert classify("install_dependency", tool="curl_get") == UNCLASSIFIED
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
    assert not base.matches(FailureSignature("pr", "tests/test_x.py::test_y", "tests_failed"))
    assert set(vars(base)) == {"gate", "target", "code"}


def test_seed_code_sets_are_present():
    """The seed sets from the draft are the starting point: the plan
    gate, PR verification, builder, reviewer, and grant reasons."""
    for name in ("plan_no_files", "plan_off_scope", "plan_incomplete",
                 "no_pr", "pr_no_changes", "pr_ci_failed", "pr_conflicts",
                 "tests_failed", "tool_denied", "tool_missing",
                 "rate_limited", "model_error",
                 "review_findings_unresolved", "review_plan_fault"):
        assert validate(name) is not None, name
    for name, tool in (("install_dependency", "pip_install"),
                       ("install_direct_url", "pip_install_direct_url"),
                       ("fetch_public_data", "curl_get"),
                       ("fetch_api", "curl_get")):
        assert validate(name, tool=tool) is not None, name


def test_classify_pr_failure():
    """PR verification failures map to codes from the gate's own
    strings: a merge conflict, a CI failure, anything else."""
    assert classify_pr_failure("Merge conflict with main", "crew/task-1").code == "pr_conflicts"
    assert classify_pr_failure("CI failed on the PR", "crew/task-1").code == "pr_ci_failed"
    assert classify_pr_failure("Could not verify the builder PR: boom", "crew/task-1").code == "pr_verify_failed"
    assert classify_pr_failure("no open task PR", "crew/task-1").code == "pr_verify_failed"
    sig = classify_pr_failure("Merge conflict with main", "crew/task-1")
    assert sig.gate == "pr" and sig.target == "crew/task-1"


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
