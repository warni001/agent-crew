Feature: Every agent's response is returned and logged

  Scenario: A run returns each role's response in pipeline order and logs it
    Given a prepare-mode task with a planner, a builder, a reviewer, and a merger
    When the task runs
    Then the outputs are the four roles' responses in pipeline order
    And each role's response text is non-empty
    And each role's response is logged

  Scenario: Each returned output matches what was logged for that role
    Given a prepare-mode task with a planner, a builder, a reviewer, and a merger
    When the task runs
    Then each role's returned output contains its expected response, and so does its log line
