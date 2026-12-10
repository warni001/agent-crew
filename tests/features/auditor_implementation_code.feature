Feature: Auditor judges the test against the behavior and the code (in Gherkin)

  Scenario: Audit input carries the implementation source
    Given a builder failure with a failing test
    When the audit turn builds its input
    Then the input carries the failing test's source, the behavior, and the implementation source for the plan's files

  Scenario: Audit still runs only on failure
    Given a builder run with no failure
    When the router proceeds
    Then no audit turn runs and no audit tax is paid

  Scenario: Auditor names the side at fault from all three
    Given a failing test whose assertion contradicts the behavior but matches the code
    When the audit turn runs
    Then the prescription owner is "test"

  Scenario: Auditor prescribes the builder when the code is at fault
    Given a failing test whose assertion follows the behavior but the code does not
    When the audit turn runs
    Then the prescription owner is "builder"

  Scenario: No readable code changes nothing
    Given a builder failure with no readable implementation source
    When the audit turn builds its input
    Then the payload is exactly the payload it sent before
