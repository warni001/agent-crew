"""The reviewer must never guess a PR number.

Stopping rule (Nov 27, 2026): the reviewer kept finding a new
blocker on every round of the caps work — #75, then #89, each one
further out on the tail of edge cases, at roughly $3 and 30 minutes
a round — because its instructions gave it no sense of proportion
and no stopping rule. The fix: it weighs each objection against
another round, and before requesting changes it checks the sign-off
ledger — a prior changes_requested means the PR has already been
around the loop once, so it approves with the residual risks noted
instead of requesting changes again.
"""

from __future__ import annotations

import pytest

from conftest import require_crew


@pytest.fixture
def reviewer_instructions():
    roles_mod = require_crew("roles")
    config = require_crew("config").CrewConfig(azure_openai_endpoint="https://example.openai.azure.com")
    return roles_mod.build_roles(config)["reviewer"].default_options["instructions"]


def test_reviewer_uses_verified_pr_and_head(reviewer_instructions):
    text = reviewer_instructions
    assert "head SHA supplied by the workflow" in text
    assert "If the head moved, stop" in text


def test_list_open_prs_is_in_reviewer_toolset():
    """The reviewer needs list_open_prs to find the PR itself; the
    builder's response text is not a reliable source for the number
    (the #75 run proved it — the reviewer read a refusal and
    invented PR #1)."""
    tools_mod = require_crew("tools")
    names = [t.name for t in tools_mod.REVIEW_TOOLS]
    assert "list_open_prs" in names
    all_names = [t.name for t in tools_mod.ALL_TOOLS]
    assert "list_open_prs" in all_names


def test_reviewer_weighs_objections_against_another_round(reviewer_instructions):
    text = reviewer_instructions
    assert "the $3 per-task cap is the ceiling" in text
    assert "typically costs well under $1" in text
    assert "not a reason to block" in text
    assert "check_review_sign_off" in text
    assert "already been around the loop once" in text
    assert "thinner tail of" in text


def test_check_review_sign_off_is_in_reviewer_toolset():
    """The reviewer needs check_review_sign_off to tell a first review
    from a rework round: a prior changes_requested sign-off means this
    PR has already been around the loop once, so the reviewer escalates
    instead of requesting changes again (the #89 round proved the loop
    — the reviewer found a new blocker on every round, each one further
    out on the tail of edge cases)."""
    tools_mod = require_crew("tools")
    names = [t.name for t in tools_mod.REVIEW_TOOLS]
    assert "check_review_sign_off" in names
    all_names = [t.name for t in tools_mod.ALL_TOOLS]
    assert "check_review_sign_off" in all_names
