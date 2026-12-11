Feature: Validated failure signatures

  Scenario: An invented code cannot cause a loop
    Given the plan gate twice emits the same unregistered code and target
    When the router processes the task
    Then both rejections appear in the trace before the PR is reviewed

  Scenario: Rephrasing does not hide a repeated finding
    Given two rejections record the same finding ID with different notes
    When the router processes the task
    Then the run stalls as "task_loop_detected" with "reviewer:42:missing-assertion:review_findings_unresolved"
    And the loop evidence includes both versions of the notes

  Scenario Outline: Shared wording does not establish finding identity
    Given two rejections share an opening line with <identity>
    When the router processes the task
    Then the latest rejection remains available for normal settlement

    Examples:
      | identity      |
      | different IDs |
      | no IDs        |

  Scenario: CI reruns preserve failed check identity
    Given the check named "test" fails on two runs with different URLs
    When the PR gate reports the blockers
    Then both signatures match on PR check "test" with code "pr_ci_failed"
