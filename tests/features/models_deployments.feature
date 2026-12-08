Feature: Models section names the live reviewer and auditor deployments
  The docs describe which model actually serves each role.

  Scenario: Models sentence names Luna for the reviewer and Sol for the auditor
    Given docs/crew-instructions.md
    When the Models section is read
    Then it names Luna for the reviewer
    And it names Sol for the auditor
    And it does not state that Luna is deployed for the auditor
