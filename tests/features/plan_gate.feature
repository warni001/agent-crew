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

  Scenario Outline: Reject a plan calling for a disallowed shell command
    Given a verified file plan with disallowed command "<command>"
    When the plan gate checks the plan
    Then the gate rejects the plan as "plan_unexecutable" for "<command>"

    Examples:
      | command                          |
      | rm -rf /tmp/x                    |
      | pytest tests/test_routing.py     |
      | pip install requests             |
      | curl -X POST https://example.com |
      | sed -i s/x/y/ crew/tools.py      |

  Scenario: Accept a plan quoting a helper signature
    Given a verified file plan quoting helper signature "shell_command_counts(issue_number, *, decision=\"allow\")"
    When the plan gate checks the plan
    Then the plan is accepted

  Scenario Outline: Accept a plan quoting a shell-log counting key
    Given a verified file plan quoting counting key "<key>"
    When the plan gate checks the plan
    Then the plan is accepted

    Examples:
      | key                |
      | pip index versions |
      | pip show           |
      | pip download       |
      | pip list           |

  Scenario: Reject a plan calling for a tool the builder does not have
    Given a verified file plan with non-builder tool "check_review_sign_off"
    When the plan gate checks the plan
    Then the gate rejects the plan as "plan_unexecutable" for "check_review_sign_off"

  Scenario: Accept a plan using only allowed commands and tools
    Given a verified file plan with allowed commands and tools
    When the plan gate checks the plan
    Then the plan is accepted

  Scenario: An && chain with a non-allowlisted segment is rejected
    Given a plan calling for git status && env
    When the plan gate checks the plan
    Then the gate rejects the plan as "plan_unexecutable" for "git status && env"

  Scenario: An && chain of allowlisted commands is accepted
    Given a plan calling for git status && git log
    When the plan gate checks the plan
    Then the executability check returns "None"

  Scenario: && inside quotes is not a split point
    Given a plan calling for git log --grep="x && y"
    When the plan gate checks the plan
    Then the executability check returns "None"

  Scenario: A backtick inside a quoted command is rejected
    Given a plan calling for git log --grep="x `y` z"
    When the plan gate checks the plan
    Then the gate rejects the plan as "plan_unexecutable" for a command with a backtick inside quotes

  Scenario: A command spanning two lines is rejected
    Given a plan calling across two lines for git status and env
    When the plan gate checks the plan
    Then the gate rejects the plan as "plan_unexecutable" for a command spanning two lines

  Scenario: A multiline command with no spaces is rejected
    Given a plan calling across two lines for env and pwd
    When the plan gate checks the plan
    Then the gate rejects the plan as "plan_unexecutable" for a multiline command with no spaces
