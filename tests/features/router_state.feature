Feature: Route by task state, not by sequence position

  Scenario: Open PR with no outstanding findings goes to the reviewer
    Given a task with an open PR on "crew/task-<n>" and no outstanding findings
    When the router picks the next agent
    Then it sends the task to the "reviewer" with "0" builder invocations

  Scenario: No open PR goes to the planner
    Given a task with no open PR on its branch
    When the router picks the next agent
    Then it sends the task to the "planner" for a coding plan

  Scenario: Reviewer findings go back to the planner with the findings attached
    Given a task with reviewer findings recorded against its PR
    When the router picks the next agent
    Then it sends the task to the "planner" with the findings attached

  Scenario: No transition depends only on sequence position
    Given every transition in the router
    When each transition is read
    Then each names the state it responds to, not a "next" step in a sequence

  Scenario: Every new transition ships with an offline test
    Given a new state-to-agent transition
    When the offline suite runs
    Then "1" test pins that mapping, and the suite passes
