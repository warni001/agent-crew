Feature: Budget stops apply at the global and per-task boundaries

  Scenario: The crew stops before starting at $190
    Given the default crew budget and an unexpired global deadline
    When independent runs start with $189.99 and $190.00 in tracked spend
    Then only the run below $190 starts and the other reports the $190.00 stop line

  Scenario Outline: A per-task cap stops the attempt but not the crew
    Given the default crew budget and an unexpired global deadline
    When independent attempts reach just below and exactly the <cap> cap
    Then only the boundary attempt stalls with "<reason>" before the builder runs
    And another task starts without resetting cumulative spend

    Examples:
      | cap        | reason          |
      | $3.00      | task_cost_limit |
      | 59 minutes | task_time_limit |
