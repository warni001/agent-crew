Feature: Reviewer receives a curated handoff, not a full transcript (in Gherkin)

  Scenario: Reviewer input carries the plan and the verified PR
    Given a verified PR on the task branch
    When the reviewer node builds its input
    Then the input carries the "plan_text", the PR number, and the head "H"

  Scenario: Reviewer input carries the builder's final text and test decisions
    Given a builder response with a final text and "2" failing-test decisions
    When the reviewer node builds its input
    Then the input carries the final text and both test decisions

  Scenario: Reviewer input carries no raw tool transcript
    Given a builder response with tool call and result pairs
    When the reviewer node builds its input
    Then the input carries "0" raw tool call/result pairs

  Scenario: Other roles' inputs are unchanged
    Given the planner and builder handoffs
    When their inputs are built
    Then they still carry the previous agent's messages verbatim
