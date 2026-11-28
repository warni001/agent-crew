"""Offline checks for the configured credit guard."""

from datetime import datetime, timedelta, timezone

import pytest

from crew.config import CrewConfig
from crew.credit import should_stop, stop_threshold_usd

DEADLINE = datetime(2026, 12, 26, 20, 8, 36, tzinfo=timezone.utc)
BEFORE = DEADLINE - timedelta(seconds=1)


def test_default_budget_and_deadline():
    config = CrewConfig.from_env({})
    assert config.budget_limit_usd == 200.0
    assert stop_threshold_usd(config.budget_limit_usd) == 190.0
    assert config.deadline_iso == "2026-12-26T20:08:36Z"


@pytest.mark.parametrize(
    "spent, now, expected",
    [
        (189.99, BEFORE, False),
        (190.0, BEFORE, True),
        (250.0, BEFORE, True),
        (0.0, BEFORE, False),
        (0.0, DEADLINE, True),
        (0.0, DEADLINE + timedelta(seconds=1), True),
        (-5.0, BEFORE, False),
        (-5.0, DEADLINE, True),
    ],
)
def test_default_stop_boundaries(spent, now, expected):
    config = CrewConfig.from_env({})
    assert should_stop(spent, config.budget_limit_usd, config.deadline_iso, now) is expected


@pytest.mark.parametrize(
    "var, value, spent, now",
    [
        ("CREW_BUDGET_LIMIT_USD", "100", 95.0, BEFORE),
        ("CREW_DEADLINE", BEFORE.isoformat(), 0.0, BEFORE),
    ],
)
def test_env_override_changes_stop_decision(monkeypatch, var, value, spent, now):
    monkeypatch.delenv("CREW_BUDGET_LIMIT_USD", raising=False)
    monkeypatch.delenv("CREW_DEADLINE", raising=False)
    default = CrewConfig.from_env()
    assert not should_stop(spent, default.budget_limit_usd, default.deadline_iso, now)
    monkeypatch.setenv(var, value)
    config = CrewConfig.from_env()
    assert should_stop(spent, config.budget_limit_usd, config.deadline_iso, now)
