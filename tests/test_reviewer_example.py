"""The reviewer skill's worked example must pass record_sign_off.

The example is the single source: the test reads it out of
skills/reviewer/SKILL.md (the ```signoff block) and submits it
through the real record_sign_off, with the gh CLI mocked — the same
fixture tests/test_record_sign_off.py uses. If the example or the
sign-off validation drifts, this fails.
"""
import json
import re
from pathlib import Path
from unittest.mock import Mock

import pytest

from crew import tools
from crew.ledger import Ledger

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL = REPO_ROOT / "skills" / "reviewer" / "SKILL.md"


def _worked_example() -> dict:
    """The example sign-off, extracted from the reviewer skill."""
    blocks = re.findall(r"```signoff\n(.*?)```", SKILL.read_text(), re.DOTALL)
    assert len(blocks) == 1, (
        f"expected exactly one ```signoff block in {SKILL}, found {len(blocks)}"
    )
    return json.loads(blocks[0].strip())


@pytest.fixture
def review_env(monkeypatch, tmp_path):
    path = tmp_path / "ledger.jsonl"
    monkeypatch.setenv("CREW_LEDGER_PATH", str(path))
    monkeypatch.setenv("REVIEWER_GITHUB_TOKEN", "reviewer-fixture")
    monkeypatch.setenv("GH_TOKEN", "crew-fixture")
    monkeypatch.setenv("GITHUB_TOKEN", "crew-fixture")
    return Ledger(path)


def test_worked_example_sign_off_records(monkeypatch, review_env):
    example = _worked_example()
    assert example["notes"].startswith("Plan fault: "), (
        "a plan-fault example must start its notes with the Plan fault: line"
    )
    assert example["fault_target"] == "plan"

    def popen(cmd, *, env, **kwargs):
        proc = Mock(returncode=0)
        proc.communicate.return_value = (
            json.dumps({"headRefOid": example["head_sha"], "state": "OPEN", "isDraft": False}),
            "",
        )
        return proc

    monkeypatch.setattr(tools.subprocess, "Popen", popen)
    result = tools.record_sign_off(
        example["pr_number"], example["verdict"], example["head_sha"],
        example["notes"], example["fault_target"],
    )
    assert "recorded" in result
    entries = review_env.sign_offs(example["pr_number"])
    assert len(entries) == 1
    assert entries[0]["verdict"] == "changes_requested"
    assert entries[0]["fault_target"] == "plan"
    assert entries[0]["head_sha"] == example["head_sha"]
    assert entries[0]["notes"] == example["notes"]
