Feature: One shared FakeAgent

  Scenario: Duplicate FakeAgent definitions do not remain
    Given the three test modules that previously defined FakeAgent
    When Python class definitions under tests are inspected
    Then only tests/fake_agent.py defines FakeAgent
    And all three modules import the shared class

  Scenario: Every caller gets session tracking
    Given the FakeAgent exposed by each of the three test modules
    When each fake runs with a session
    Then each fake records the exact supplied session

  Scenario: Existing FakeAgent imports remain compatible
    Given the existing FakeAgent import paths through test_sequential and test_observability
    When FakeAgent is imported through those paths
    Then both paths expose the same FakeAgent class as test_builder_gate
