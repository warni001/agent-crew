Feature: Durable builder shell audit

  Scenario: An allowed builder shell command is recorded
    Given the builder has an allowed shell command for issue 371
    When the command executes and the controller handles its reply
    Then the ledger records the command with decision "allow", issue 371, and a UTC timestamp
    And the record does not contain stdout, stderr, or a denial reason

  Scenario: A refused builder shell command is recorded without losing the routing diagnostic
    Given the builder has a shell command the policy refuses for issue 371
    When the controller handles the policy refusal
    Then the ledger records the command with decision "deny", issue 371, a UTC timestamp, and the policy reason
    And the task stalls as "builder_failed" with "tool_blocked" and the denied command

  Scenario: Shell records remain readable after the run ends
    Given a builder run for issue 371 produced 1 allowed and 1 denied shell decision
    When a fresh ledger queries the same store after the writer closes
    Then issue 371 returns both shell records
    And issue 372 returns no shell records

  Scenario: Shell usage is countable by subcommand
    Given issue 371 has 3 allowed invocations and 1 refusal for "pip index versions"
    When the ledger counts shell usage for issue 371
    Then the default count for "pip index versions" is 3
    And the count for decision "deny" is 1
