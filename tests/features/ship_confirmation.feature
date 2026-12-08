Feature: A confirmed merge is reported at the approved head

  Scenario Outline: The merger reports a confirmed merge without a merger model
    Given a ship that confirms the merge at the approved head
    When the task runs with prefix "<prefix>"
    Then the merger reports the confirmed merge at the approved head

    Examples:
      | prefix |
      |        |
      | [ship] |
