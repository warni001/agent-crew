Feature: Prepare mode runs the pipeline in order

  Scenario: A prepare-mode task runs planner, builder, reviewer, merger
    Given a prepare-mode task with a planner, a builder, a reviewer, and a merger
    When the task runs
    Then the outputs are the four roles' responses in pipeline order
