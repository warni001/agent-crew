Feature: Builder shell scripts allowlist

  Scenario: Refresh model prices
    Given the repository checkout contains "scripts/refresh-model-prices.py"
    When the builder shell policy checks "python3 scripts/refresh-model-prices.py --dry-run --model gpt-6-luna"
    Then the decision is "allow"

  Scenario: Run a Python script under scripts
    Given the checkout contains a file at "scripts/task.py"
    When the builder shell policy checks "python3 scripts/task.py --help"
    Then the decision is "allow"

  Scenario Outline: Deny the root deployment script
    Given the checkout contains a file at "deploy.sh"
    When the builder shell policy checks "<command>"
    Then the decision is "deny"

    Examples:
      | command        |
      | ./deploy.sh    |
      | bash deploy.sh |

  Scenario: Deny the crew entry point
    Given the checkout contains a file at "crew/__main__.py"
    When the builder shell policy checks "python3 crew/__main__.py --help"
    Then the decision is "deny"

  Scenario: Deny an otherwise unallowed file outside scripts
    Given the checkout contains a file at "other.py"
    When the builder shell policy checks "python3 other.py"
    Then the decision is "deny"

  Scenario Outline: Common commands are allowed by default
    Given the repository checkout contains "scripts/refresh-model-prices.py"
    When the builder shell policy checks "<command>"
    Then the decision is "allow"

    Examples:
      | command                                                      |
      | python -m pip install --user packaging                       |
      | python -m pip install https://example.com/packaging-1.tar.gz  |
      | curl -fsSL https://example.com                               |
      | npm install example                                          |
      | node --version                                               |

  Scenario Outline: Default shell denies protected commands
    Given the repository checkout contains "scripts/refresh-model-prices.py"
    When the builder shell policy checks "<command>"
    Then the decision is "deny"
    And the decision names the denylist

    Examples:
      | command             |
      | env                 |
      | git apply fix.patch |
