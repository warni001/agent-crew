Feature: Prepare-mode plan comments record routing without controlling delivery

  Scenario Outline: Prepare runs record plans and finish at the merger
    Given a prepare task <case>
    When the prepare pipeline runs
    Then the final reply is authored by "merger"
    And <posts> comments are posted in this order with builder runs: <timeline>
    And audit runs <audits> times and loop diagnosis runs <diagnoses> times

    Examples:
      | case                          | posts | timeline                                                                                                                                | audits | diagnoses |
      | with a first plan             | 1     | Plan 1 — first plan, builder                                                                                                            | 0      | 0         |
      | with an audit amendment       | 3     | Plan 1 — first plan, builder, Audit prescription, Plan 2 — amended plan after audit, builder                                            | 1      | 0         |
      | with a loop-diagnosis amendment | 4    | Plan 1 — first plan, builder, Audit prescription, Plan 2 — amended plan after audit, builder, Plan 3 — amended plan after loop diagnosis, builder | 1 | 1 |
      | without an issue number       | 0     | builder                                                                                                                                | 0      | 0         |

  Scenario: A failed plan-comment post does not stop the run
    Given a prepare task whose plan-comment post fails
    When the prepare pipeline runs
    Then orchestration logs a warning containing the injected failure detail
    And 0 comments are posted in this order with builder runs: failed post, builder
    And the final reply is authored by "merger"
