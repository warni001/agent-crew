Feature: The plan gate checks parsed Gherkin scenarios

  Scenario: Accept two complete multiline scenarios
    Given a verified file plan with two complete multiline scenarios
    When the plan gate checks the plan
    Then the plan is accepted

  Scenario Outline: Reject invalid plan behavior with a specific diagnostic
    Given a verified file plan with "<defect>"
    When the plan gate checks the plan
    Then the gate rejects Behavior as "plan_incomplete" with "<diagnostic>"

    Examples:
      | defect                       | diagnostic                        |
      | no behavior section          | missing Gherkin                   |
      | no Feature line              | missing Feature line              |
      | one scenario                 | section has 1 Scenario block     |
      | one scenario and one outline | section has 1 Scenario block     |
      | malformed Gherkin            | invalid Gherkin                   |
      | missing Given                | Scenario 2 has no Given step      |
      | missing When                 | Scenario 2 has no When step       |
      | missing Then                 | Scenario 2 has no Then step       |
      | no negative case             | no negative case                  |
      | negation only in a title     | no negative case                  |
      | a literal only in setup      | Scenario 1 has no concrete value  |
