Feature: Named routing transitions, audited retries, and loop detection

  Scenario: A verified change reaches the merger after approval
    Given the planner supplies a verified plan and the builder delivers a verified PR
    When the router processes the task
    Then the trace shows plan verification, PR verification, and approval in order

  Scenario Outline: An unverified plan goes back to the planner
    Given the planner first submits a plan with "<defect>"
    When the router processes the task
    Then the planner receives "<diagnostic>" before an amended plan reaches the builder

    Examples:
      | defect             | diagnostic                                   |
      | missing scenarios  | missing Gherkin                              |
      | failed read result | Error: Function failed                       |
      | read exception     | read_file('missing.py'): missing file        |
      | wrong file read    | did not verify 'crew/roles.py'                |

  Scenario Outline: A builder failure goes through audit before retry
    Given the builder first reports "<failure>" and then delivers a verified PR
    When the router processes the task
    Then the planner receives "<evidence>" and the audit prescription before the builder receives the amended plan

    Examples:
      | failure          | evidence                          |
      | no PR            | no open task PR                  |
      | no action        | Builder made no tool calls       |
      | verification     | Could not verify the builder PR  |
      | blocked tool     | denied command: node --version   |

  Scenario: A failed delivery is not retried blindly
    Given a missing PR and no audit available
    When the router processes the task
    Then the run stalls as "builder_no_pr" with "no open task PR"
    And the trace contains no retry

  Scenario Outline: The router distinguishes repeated and distinct failures
    Given the builder outcomes are "<outcomes>"
    When the router processes the task
    Then the run ends with "<result>" after <attempts> builder attempts

    Examples:
      | outcomes                       | result             | attempts |
      | no PR, no PR                   | task_loop_detected | 2        |
      | no PR, no commit, delivered    | left open          | 3        |
      | no PR, no commit, blocked tool | builder_failed     | 3        |

  Scenario: Unclassified failures do not match each other
    Given the plan gate returns two unclassified failures and then accepts the plan
    When the router processes the task
    Then both rejections appear in the trace before the PR is reviewed

  Scenario: Repeated plan-gate rejections for a missing Feature line detect a loop
    Given the plan gate rejects two plans for a missing Feature line
    When the router processes the task
    Then the run stalls as "task_loop_detected" with "plan:Behavior:plan_incomplete"

  Scenario: Reviewer changes require repair and fresh approval
    Given the reviewer requests changes and approves the repaired head
    When the router processes the task
    Then the trace shows repair followed by approval of the new head

  Scenario: A second review with the same finding detects a loop
    Given the reviewer repeats the finding on the repaired head
    When the router processes the task
    Then the run stalls as "task_loop_detected" with "review_findings_unresolved"
    And the evidence includes the reviewer to builder transition and both findings

  Scenario: A plan fault goes back to the planner
    Given the reviewer finds fault with the plan rather than the build
    When the router processes the task
    Then the planner receives the review finding and the amended plan goes to the builder

  Scenario: The planner escalates a question
    Given the planner asks a question with options and a recommendation
    When the router processes the task
    Then the run stalls as "planner_question" with "Which approach?"
    And the stall contains the options and recommendation before any build

  Scenario: The denylist wins over a planner grant
    Given the planner requests the denied grant "env"
    When the router processes the task
    Then the run stalls as "grant_denied" with "env"
    And no builder or reviewer output is recorded
