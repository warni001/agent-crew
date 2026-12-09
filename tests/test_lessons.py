"""Offline operator and ledger tests for repo lessons."""

from unittest import mock

import pytest

from crew import __main__ as main
from crew.ledger import Ledger


def test_active_lessons_resolve_state_before_capping(tmp_path):
    repo = "warni001/agent-crew"
    other = "other/repo"
    ledger = Ledger(tmp_path / "ledger.jsonl")
    for i in range(7):
        ledger.record_lesson(repo, str(i), f"Correction {i}", f"Reason {i}")
    ledger.record_lesson(other, "0", "Other correction", "Other reason")
    ledger.record_lesson(repo, "0", "Edited correction", "Edited reason")
    ledger.retire_lesson(repo, "6", "Enforced in code")
    # Check the matching retirement, regardless of its append position.
    retirement = next(row for row in ledger.entries() if row["event"] == "lesson_retired"
                      and row["repo"] == repo and row["lesson_id"] == "6")
    assert retirement["reason"] == "Enforced in code"
    reopened = Ledger(ledger.path)
    lessons = reopened.active_lessons(repo)
    assert [row["lesson_id"] for row in lessons] == ["0", "5", "4", "3", "2"]
    # Check the edited payload by ID, without pinning unrelated fields.
    edited = next(row for row in lessons if row["lesson_id"] == "0")
    assert edited["correction"] == "Edited correction"
    assert edited["rationale"] == "Edited reason"
    assert [row["lesson_id"] for row in reopened.active_lessons(repo, limit=None)] == [
        "0", "5", "4", "3", "2", "1",
    ]
    assert reopened.active_lessons(other)[0]["correction"] == "Other correction"


@pytest.mark.parametrize("value", ["", " ", "a\nb", "a\u2028b", "a" * 241])
def test_invalid_lesson_text_is_not_stored(tmp_path, value):
    ledger = Ledger(tmp_path / "ledger.jsonl")
    with pytest.raises(ValueError, match="correction"):
        ledger.record_lesson("owner/repo", "id", value, "reason")
    assert ledger.entries() == []


@pytest.fixture
def local_ledger(tmp_path, monkeypatch):
    monkeypatch.delenv("CREW_LEDGER_TABLE_URL", raising=False)
    monkeypatch.delenv("CONTAINER_APP_NAME", raising=False)
    monkeypatch.setenv("CREW_LEDGER_PATH", str(tmp_path / "ledger.jsonl"))


def test_lesson_commands_do_not_start_task(local_ledger, monkeypatch, capsys):
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    monkeypatch.delenv("FOUNDRY_PROJECT_ENDPOINT", raising=False)
    monkeypatch.delenv("FOUNDRY_GPT_ENDPOINT", raising=False)
    run = mock.Mock(side_effect=AssertionError("unexpected task run"))
    monkeypatch.setattr(main, "run_one_task", run)
    assert main.main(["--record-lesson", "example", "Original", "Old reason"]) == 0
    assert main.main(["--record-lesson", "example", "Edited", "New reason"]) == 0
    assert capsys.readouterr().out == "Recorded lesson example\n" * 2
    assert main.main(["--list-lessons"]) == 0
    assert capsys.readouterr().out == "example: Edited (Why: New reason)\n"
    assert main.main(["--retire-lesson", "example", "Superseded"]) == 0
    assert main.main(["--list-lessons"]) == 0
    assert capsys.readouterr().out == "Retired lesson example\nNo active lessons.\n"
    run.assert_not_called()


def test_lesson_command_does_not_confirm_failed_append(local_ledger, monkeypatch, capsys):
    monkeypatch.setattr(Ledger, "record", mock.Mock(side_effect=OSError("read only")))
    assert main.main(["--record-lesson", "example", "A correction", "A reason"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "read only" in captured.err
