Feature: Each handoff carries a composed delegation message (in Gherkin)

  Scenario: Builder receives a delegation message
    Given a verified plan for a task
    When the router hands off to the "builder"
    Then the builder's input carries a delegation message naming the objective, the output format, and the "3" attempt cap

  Scenario: Reviewer receives a delegation message
    Given a verified PR on the task branch
    When the router hands off to the "reviewer"
    Then the reviewer's input carries a delegation message naming PR "#N" at head "H" and the sign-off output format

  Scenario: Delegation message is composed by the router in code
    Given a handoff between two roles
    When the delegation message is read
    Then it is built from structured fields, not copied from the previous agent's prose

  Scenario: Previous messages still ride along for evidence
    Given a handoff with a delegation message
    When the next role's input is read
    Then the previous agent's messages are still present after the delegation message
