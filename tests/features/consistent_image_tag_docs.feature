Feature: Consistent image-tag docs

  Scenario: No :latest anywhere
    Given the docs
    When searched for ":latest"
    Then no doc presents :latest as published or used

  Scenario: The Jobs image statement matches the deploy configuration
    Given the deploy job updates the app and the batch, liveness, and smoke Jobs
    When the crew instructions describe a merge deploy
    Then only the builder sandbox Job keeps the image deploy.sh last applied
