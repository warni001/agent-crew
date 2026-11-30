"""Append-only JSON-lines ledger. The reviewer sign-off and every gate
decision land here, so a run can be audited after the fact without
re-reading chat history.

One line per event: {"ts": ..., "event": ..., ...fields}. No locking —
single-process v1.
shortcut: no file locking, single crew process only; add locking when a second writer exists.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path


# Keep each task's lesson context small even when every slot is filled.
_LESSON_TEXT_MAX = 240
_LESSON_LIMIT = 5


def _lesson_line(field: str, value: object) -> str:
    if (isinstance(value, str) and value.strip() and value.isprintable()
            and len(value) <= _LESSON_TEXT_MAX):
        return value.strip()
    raise ValueError(f"{field} must be a nonempty printable line of at most {_LESSON_TEXT_MAX} characters")


class Ledger:
    """Append-only event log at `path` (default crew-ledger.jsonl)."""

    def __init__(self, path: str | Path = "crew-ledger.jsonl") -> None:
        self.path = Path(path)

    def record(self, event: str, **fields: object) -> dict:
        """Append one event, return the entry written."""
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            **fields,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
        return entry

    def entries(self) -> list[dict]:
        """All entries in order; empty list when the ledger does not exist."""
        if not self.path.exists():
            return []
        out = []
        with self.path.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    out.append(json.loads(line))
        return out

    def sign_offs(self, pr_number: int | None = None) -> list[dict]:
        """Reviewer sign-off entries, optionally for one PR."""
        rows = [e for e in self.entries() if e.get("event") == "review_sign_off"]
        if pr_number is not None:
            # A stored pr_number must be an actual integer to match:
            # a JSON `true` compares equal to 1 in Python (bool is an
            # int subclass), so a malformed approval with
            # pr_number: true would otherwise count for PR #1.
            rows = [
                e for e in rows
                if type(e.get("pr_number")) is int
                and e["pr_number"] == pr_number
            ]
        return rows

    def record_lesson(self, repo: str, lesson_id: str, correction: str, rationale: str) -> dict:
        """Append a new lesson or replace the current one with the same ID."""
        return self.record(
            "lesson", repo=repo, lesson_id=_lesson_line("lesson ID", lesson_id),
            correction=_lesson_line("correction", correction),
            rationale=_lesson_line("rationale", rationale),
        )

    def retire_lesson(self, repo: str, lesson_id: str, reason: str) -> dict:
        """Append a retirement without deleting the lesson's history."""
        return self.record(
            "lesson_retired", repo=repo, lesson_id=_lesson_line("lesson ID", lesson_id),
            reason=_lesson_line("retirement reason", reason),
        )

    def active_lessons(self, repo: str, *, limit: int | None = _LESSON_LIMIT) -> list[dict]:
        """Newest active revisions first; use limit=None for an operator inventory."""
        rows = []
        seen = set()
        for entry in reversed(self.entries()):
            if limit is not None and len(rows) >= limit:
                break
            if entry.get("repo") != repo or entry.get("event") not in ("lesson", "lesson_retired"):
                continue
            lesson_id = _lesson_line("lesson ID", entry.get("lesson_id"))
            if lesson_id in seen:
                continue
            seen.add(lesson_id)
            if entry["event"] == "lesson":
                rows.append({
                    "lesson_id": lesson_id,
                    "correction": _lesson_line("correction", entry.get("correction")),
                    "rationale": _lesson_line("rationale", entry.get("rationale")),
                })
        return rows
