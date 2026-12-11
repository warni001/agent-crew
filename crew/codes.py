"""Shared failure code registry: one validation path and one canonical
label per meaning.

A code is a (name, gate, definition) entry. The definition is
one line stating what counts as that code and what does not — a code
with no definition is not a code. Codes are namespaced by gate: a
code's name starts with its gate's prefix (`plan_`, `pr_`,
`review_`, and so on), so the gate is readable from the code. The
seed names from the part 2 draft are kept verbatim where they
already carry the gate (`no_pr`, `tests_failed`, `tool_denied`,
`rate_limited`, `model_error`); the registry's `gate` field is
authoritative for those, and new codes follow the prefix
convention.

Reason-code assignment is total: the code that assigns a reason
code returns a defined code or `unclassified` for every failure it
handles — never nothing, never an invented string. A value outside
the set is rejected (it does not enter the registry and is not
treated as a code); a failure no code covers is `unclassified`.
`unclassified` never matches anything, including another
`unclassified`, so the unknown bucket cannot false-positive a loop.

The set is a moving target by design: new codes are added only by
a code change (PR + test) when a genuinely new failure mode
appears. Matching is per-run, so the set can evolve between runs
without breaking anything.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# The unknown bucket. Never matches anything, including itself.
UNCLASSIFIED = "unclassified"

# A failing excerpt is bounded at 4 KB, truncated, not summarized.
EXCERPT_MAX_BYTES = 4096


@dataclass(frozen=True)
class Code:
    """A canonical failure label, its gate, and a one-line definition."""
    name: str
    gate: str
    definition: str


def _failure(name: str, gate: str, definition: str) -> Code:
    return Code(name, gate, definition)


# A mode not covered is `unclassified` until a PR adds it.
REGISTRY: dict[str, Code] = {
    # Plan gate.
    "plan_no_files": _failure(
        "plan_no_files", "plan",
        "Planner's Files list empty or missing — no Files declaration, or an empty list."),
    "plan_off_scope": _failure(
        "plan_off_scope", "plan",
        "Plan targets the wrong files or approach — a file it did not verify or find, "
        "a create target that already exists, a human-only path, or a plan that "
        "contradicts the ship mode."),
    "plan_incomplete": _failure(
        "plan_incomplete", "plan",
        "Plan missing a required part — a malformed Files line, an invalid "
        "Files entry or path, a failed read, or a Behavior section that is missing, "
        "too short, has no negative case, or has no concrete value."),
    "plan_behavior_last": _failure(
        "plan_behavior_last", "plan",
        "The Behavior section is present but follows Files or other plan content."),
    "plan_unexecutable": _failure(
        "plan_unexecutable", "plan",
        "The plan calls for a tool outside the builder's set or a command outside the shell allowlist."),
    "plan_no_edit_retarget": _failure(
        "plan_no_edit_retarget", "plan",
        "Planner's verification request names a different PR than the explicitly authorized no-edit PR."),
    # PR verification.
    "no_pr": _failure(
        "no_pr", "pr",
        "Builder produced no PR — no open task PR for the branch, or the sandbox "
        "did not report a clean task head."),
    "pr_no_changes": _failure(
        "pr_no_changes", "pr",
        "The branch has no task commit ahead of main — the builder opened no "
        "committable change."),
    "pr_ci_failed": _failure(
        "pr_ci_failed", "pr",
        "CI checks failed on the verified head — a check the gate reports as failed, "
        "not a check still waiting."),
    "pr_conflicts": _failure(
        "pr_conflicts", "pr",
        "The PR conflicts with main — GitHub reports mergeable CONFLICTING."),
    "pr_verify_failed": _failure(
        "pr_verify_failed", "pr",
        "PR verification could not verify the PR — the head moved, auto-merge was "
        "already enabled, or GitHub returned no valid PR number or head."),
    # Builder.
    "tests_failed": _failure(
        "tests_failed", "builder",
        "The full offline suite is still red after the builder's turn — at least "
        "one pytest node failed."),
    "tool_denied": _failure(
        "tool_denied", "builder",
        "The builder's shell policy rejected a command before execution."),
    "tool_missing": _failure(
        "tool_missing", "builder",
        "Builder blocked on a tool not in its set — the builder needs a capability "
        "its tool set does not provide."),
    "builder_no_action": _failure(
        "builder_no_action", "builder",
        "Builder made no tool calls — an empty turn, not a failed one."),
    "rate_limited": _failure(
        "rate_limited", "builder",
        "The model call hit a rate limit (429) — transient, not a plan fault."),
    "model_error": _failure(
        "model_error", "builder",
        "The model call failed for a reason other than a rate limit — a service "
        "error, a timeout, or an unparseable reply."),
    # Reviewer.
    "review_findings_unresolved": _failure(
        "review_findings_unresolved", "reviewer",
        "Reviewer raised the same blocking finding ID again on the same PR after a repair."),
    "review_plan_fault": _failure(
        "review_plan_fault", "reviewer",
        "Findings fault the plan, not the build — the plan chose the wrong files, "
        "the wrong approach, or a tool it should not have used."),
    "review_verify_insufficient": _failure(
        "review_verify_insufficient", "reviewer",
        "Reviewer found the PR a verification-only handoff named insufficient — "
        "the PR exists and is open, but it does not satisfy the issue."),
}

# Every code carries a definition. Enforced at import so a code
# added without one fails loudly instead of silently.
for _code in REGISTRY.values():
    if not _code.definition.strip():
        raise ValueError(f"code {_code.name!r} has no definition")


def validate(code: object) -> Code | None:
    """Return the registry entry for a defined failure code, or None."""
    return REGISTRY.get(code) if isinstance(code, str) else None


def classify(code: object) -> str:
    """Total assignment: a defined code, or `unclassified` when the
    value is outside the set. Never returns nothing, never invents
    a code."""
    entry = validate(code)
    return entry.name if entry is not None else UNCLASSIFIED


@dataclass(frozen=True)
class FailureSignature:
    """A structured failure: (gate name, target, reason code). The
    target is the single identifier the gate uses to distinguish
    this failure — the test name for a test failure, the file or
    plan part for a plan failure, the tool name for a tool failure.
    Raw model text, timestamps, run IDs, and token counts are never
    part of the match key. Unknown or wrong-gate codes become
    `unclassified` at construction."""
    gate: str
    target: str
    code: str

    def __post_init__(self) -> None:
        entry = validate(self.code)
        if entry is None or entry.gate != self.gate:
            object.__setattr__(self, "code", UNCLASSIFIED)

    def matches(self, other: "FailureSignature") -> bool:
        """Same failure, twice. `unclassified` never matches
        anything, including another `unclassified` — the unknown
        bucket cannot false-positive a loop."""
        if self.code == UNCLASSIFIED or other.code == UNCLASSIFIED:
            return False
        return (self.gate == other.gate and self.target == other.target
                and self.code == other.code)

    def __str__(self) -> str:
        return f"{self.gate}:{self.target}:{self.code}"


# Secrets that must never ride along in a failing excerpt. The
# display layer already redacts env var values; these cover the
# values that arrive in raw output: GitHub tokens, signed-URL
# query values, and authorization headers.
_SECRET_PATTERNS = (
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\b(?:sig|token|key|se|st)=[^&\s\"']+"),
    # An Authorization header's value is the secret — match the whole
    # line, not just the scheme: "Bearer <token>" has a space in it,
    # so \S+ alone stops at "Bearer" and leaks the token.
    re.compile(r"(?i)\bAuthorization:[^\n]*"),
)


def redact_secrets(text: str) -> str:
    """Mask secret values in raw output. The replacement is the
    literal `<redacted>` — the excerpt keeps its shape, the value
    never leaves the run."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub("<redacted>", text)
    return text


def bound_excerpt(text: str, limit: int = EXCERPT_MAX_BYTES) -> str:
    """The failing excerpt: the raw output, truncated at 4 KB, not
    summarized, secrets-redacted. Redaction runs first, so a secret
    straddling the cut is still masked; truncation is by bytes, so
    multi-byte text cannot push the excerpt past the bound."""
    redacted = redact_secrets(text)
    data = redacted.encode("utf-8")
    if len(data) <= limit:
        return redacted
    # The marker counts against the bound: text + marker is at most
    # `limit` bytes, so the marker itself cannot push the excerpt
    # past 4 KB.
    marker = "\n…[truncated]"
    keep = data[: limit - len(marker.encode("utf-8"))]
    return keep.decode("utf-8", errors="ignore") + marker


__all__ = [
    "UNCLASSIFIED", "EXCERPT_MAX_BYTES", "REGISTRY", "Code",
    "validate", "classify", "FailureSignature",
    "redact_secrets", "bound_excerpt",
]
