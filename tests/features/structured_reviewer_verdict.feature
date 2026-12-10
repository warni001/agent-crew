Feature: Reviewer verdict carries a structured fault target (in Gherkin)

  Scenario: Plan fault routes to the planner
    Given a changes_requested sign-off with fault_target "plan"
    When the router reads the sign-off
    Then it routes the task to the "planner" for a re-plan

  Scenario: Build fault routes to the builder
    Given a changes_requested sign-off with fault_target "build"
    When the router reads the sign-off
    Then it routes the task to the "builder" for repair, even if the notes quote "Plan fault:"

  Scenario: Approved sign-off needs no fault target
    Given an approved sign-off with no fault_target
    When the router reads the sign-off
    Then it routes the task to the "merger"

  Scenario: Invalid fault target is rejected
    Given a sign-off with fault_target "other"
    When record_sign_off is called
    Then it raises a "ValueError"
