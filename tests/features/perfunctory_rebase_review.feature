Feature: Perfunctory re-review after a rebase

  Scenario: Rebase-only PR passes through the planner without a plan
    Given an approved PR rebased onto main without content changes
    When the planner hands off the existing PR for verification
    Then the handoff identifies a rebase-only review without a new plan or builder run

  Scenario: Reviewer passes a rebase-only PR to the merger
    Given an approved PR rebased onto main without content changes
    When a separate issue requests rebase and merge of that PR
    Then a fresh approval says there is "no content to re-review" without a reviewer model call

  Scenario: Rebased PR with a content change gets a normal review
    Given an approved PR rebased onto main with one additional code change
    When a separate issue requests rebase and merge of that PR
    Then the reviewer inspects the changed line and does not approve it as rebase-only

  Scenario: Rebase-only PR is not rebuilt
    Given an approved PR rebased onto main without content changes
    When the planner hands off the existing PR for verification
    Then GitHub confirms the merge at the rebased head without a builder run
