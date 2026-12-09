Feature: Brittle-test tail re-expressed as behavior

  Scenario: Verify-only string takes the #399 pattern
    Given verification findings send the flow back to the planner and the flow reaches the merger
    When the fake merger returns different text
    Then the final summary identifies "merger" without pinning the reply text

  Scenario: Verify-only call counts carry their guard
    Given the verification-findings and invalid-declaration paths
    When you inspect the scoped planner and builder call counts
    Then all 3 count assertions explain the extra work they reject

  Scenario: Settlement asserts are exclusive
    Given the 3 existing settlement tests pass with normal ledger readbacks
    When the readbacks include both task_finished and task_stalled
    Then all 3 tests fail at their terminal exclusivity assertions

  Scenario: Partition list takes the subset pattern
    Given the shell audit queries both issue partitions
    When the query trace records each queried partition only once
    Then the existing test still passes with "shell-371" and "shell-372" in the trace

  Scenario: Untouched baseline sites resolved
    Given the scoped heartbeat, handoff, lesson, shipping, and sandbox assertions
    When you review each site in its enclosing test
    Then each site checks behavior or documents its exact guard, including "1 distinct audited head"

  Scenario: Missed inventory sites resolved
    Given the scoped shipping and plan-comment assertions
    When you inspect the retained exact checks
    Then the guard comments explain the merge PUT at call 11, the 2 or 3 PR views, the 2 findings, and the 1, 3, and 4 comment posts

  Scenario: Deliberate keeps untouched
    Given the baseline bucket 2 guard assertions and comments
    When you compare the scoped assertion and comment pairs
    Then all 19 documented guards and their comments remain unchanged
