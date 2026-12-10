"""The auditor skill's worked example must pass the audit parser.

The example is the single source: the test reads it out of
skills/auditor/SKILL.md (the ```json block) and runs it through
_parse_audit_reply, the same validation audit_builder_failure
applies to a live reply. If the example or the parser drifts,
this fails.
"""
import json
import re
from pathlib import Path

from crew.roles import _parse_audit_reply

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL = REPO_ROOT / "skills" / "auditor" / "SKILL.md"


def _worked_example() -> str:
    """The example audit reply, extracted from the auditor skill."""
    blocks = re.findall(r"```json\n(.*?)```", SKILL.read_text(), re.DOTALL)
    assert len(blocks) == 1, (
        f"expected exactly one ```json block in {SKILL}, found {len(blocks)}"
    )
    return blocks[0].strip()


def test_worked_example_parses_as_an_audit():
    parsed = _parse_audit_reply(_worked_example())
    assert parsed is not None, "example audit reply must pass the audit parser"
    assert parsed["verdict"]["test_follows_goal"] is False
    assert parsed["verdict"]["behavior_concrete"] is True
    assert parsed["prescription"]["owner"] == "test"
    assert parsed["prescription"]["change"].startswith("Update the test")
