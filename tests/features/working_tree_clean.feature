Feature: The test suite leaves the working tree clean

  Scenario: A plan-gate rejection under test writes no repo-root ledger
    Given a test driving orchestration with a default config
    When a plan is rejected at the gate
    Then no crew-ledger.jsonl appears in the working tree

  Scenario: A full suite run leaves the tree clean
    Given a clean checkout
    When the offline suite runs to completion
    Then git status is clean — no untracked or modified files outside ignored metadata

  Scenario: Production ledger writes are unaffected
    Given a configured ledger path
    When the crew records an event
    Then the event lands at the configured path
