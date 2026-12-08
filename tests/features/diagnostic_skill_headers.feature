Feature: Auditor and diagnosis skills state their role, goal, and constraints before the procedure

  Scenario: Auditor skill starts with its header
    Given the auditor skill file
    When the file is read
    Then it starts with "Role: Auditor", a "Goal:" line, and a bulleted "Constraints:" block
    And the goal calls for a prescription on a verified builder failure that determines whether the test, plan, or implementation should change, using the behavior description as the authority

  Scenario: Diagnosis skill starts with its header and limits when it gives a verdict
    Given the diagnosis skill file
    When the file is read
    Then it starts with "Role: Diagnosis", a "Goal:" line, and a bulleted "Constraints:" block
    And the goal calls for a verdict on whether stall evidence identifies a defect in the crew loop
    And the goal does not call for a non-null verdict without both a specific defect and a concrete code change
