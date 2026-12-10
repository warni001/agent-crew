Feature: Behavior-first plan format

  Scenario: Behavior-first plan passes the gate
    Given a plan whose Behavior section precedes the Files list and work detail
    When the gate checks it
    Then it passes, with all existing checks unchanged in substance

  Scenario: Behavior-last plan is rejected
    Given a plan whose Behavior section follows the work detail
    When the gate checks it
    Then it is rejected with the new code

  Scenario: Prose before Behavior is rejected
    Given a plan with prose before the Behavior section
    When the gate checks it
    Then it is rejected with the new code

  Scenario: Escalation plan still passes
    Given a planner escalation plan with no Behavior section
    When the gate checks it
    Then it passes, with all existing checks unchanged in substance

  Scenario: Skill example matches the new order
    Given the planner skill's worked example
    Then its Behavior section precedes its Files list and work detail

  Scenario: #408 shape still passes
    Given the #408 Plan 1 scenarios reordered Behavior-first with no other change
    Then the gate accepts them
