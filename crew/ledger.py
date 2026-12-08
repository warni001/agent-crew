"""Append-only event ledger: JSONL offline, Azure Table in deployment."""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shlex
from collections import Counter, deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from threading import Event, Thread
from time import sleep, time_ns
from urllib.parse import urlsplit
from uuid import uuid4

_SETTLED = {"task_finished", "task_failed", "task_stalled"}
_LESSON_TEXT_MAX = 240
_LESSON_LIMIT = 5


def _lesson_line(field: str, value: object) -> str:
    if (isinstance(value, str) and value.strip() and value.isprintable()
            and len(value) <= _LESSON_TEXT_MAX):
        return value.strip()
    raise ValueError(f"{field} must be a nonempty printable line of at most {_LESSON_TEXT_MAX} characters")


def _entry(event, fields):
    return {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}


def _valid_spend(row):
    usd = row.get("usd")
    return type(usd) in (int, float) and 0 <= usd < math.inf


class Ledger:
    """Append-only JSONL event log for offline use."""

    def __init__(self, path: str | Path = "crew-ledger.jsonl") -> None:
        self.path = Path(path)

    def record(self, event: str, **fields: object) -> dict:
        entry = _entry(event, fields)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
        return entry

    def entries(self) -> list[dict]:
        return _read_jsonl(self.path) if self.path.exists() else []

    def _partition(self, partition):
        return [row for row in self.entries() if _partition_key(row) == partition]

    def spend_entries(self):
        for row in self._newest("spend"):
            if _valid_spend(row):
                return [row]
        return []

    def stall_count(self, issue_number: int) -> int:
        return sum(row.get("event") == "task_stalled" and row.get("issue_number") == issue_number
                   for row in self._newest("settled"))

    def stall_fix_requested(self, issue_number: int, generation: int) -> bool:
        return any(row.get("generation") == generation
                   for row in self._newest(f"stall-fix-{issue_number}"))

    def heartbeat_checkpoint(self, issue_number: int, directive: str) -> dict | None:
        return next(self._newest(_heartbeat_partition(issue_number, directive)), None)

    def _newest(self, partition):
        return reversed(self._partition(partition))

    def sign_offs(self, pr_number: int | None = None) -> list[dict]:
        if pr_number is None:
            return [row for row in self.entries() if row.get("event") == "review_sign_off"]
        return self._partition(f"review-{pr_number}") if type(pr_number) is int else []

    def shell_commands(self, issue_number: int | None) -> list[dict]:
        """Shell audit events in append order; None selects runs without an issue."""
        return self._partition(_shell_partition(issue_number))

    def shell_command_counts(self, issue_number: int | None, *, decision: str = "allow") -> dict[str, int]:
        """Count allowed invocations by default; use decision='deny' for refusals."""
        return dict(Counter(_shell_subcommand(row["command"])
                            for row in self.shell_commands(issue_number) if row["decision"] == decision))

    def call_counts(self, issue_number: int | None) -> list[dict]:
        """Call-count events in append order; None selects runs without an issue."""
        return self._partition(_call_counts_partition(issue_number))

    def record_lesson(self, repo: str, lesson_id: str, correction: str, rationale: str) -> dict:
        return self.record(
            "lesson", repo=repo, lesson_id=_lesson_line("lesson ID", lesson_id),
            correction=_lesson_line("correction", correction),
            rationale=_lesson_line("rationale", rationale),
        )

    def retire_lesson(self, repo: str, lesson_id: str, reason: str) -> dict:
        return self.record(
            "lesson_retired", repo=repo, lesson_id=_lesson_line("lesson ID", lesson_id),
            reason=_lesson_line("retirement reason", reason),
        )

    def active_lessons(self, repo: str, *, limit: int | None = _LESSON_LIMIT) -> list[dict]:
        rows = []
        seen = set()
        for entry in self._newest(_lesson_partition(repo)):
            if limit is not None and len(rows) >= limit:
                break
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


def _read_jsonl(path):
    with Path(path).open(encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def _lesson_partition(repo):
    return "lesson-" + hashlib.sha256(repo.encode()).hexdigest()


def _heartbeat_partition(issue_number, directive):
    return f"heartbeat-{issue_number}-" + hashlib.sha256(directive.encode()).hexdigest()


def _shell_partition(issue_number):
    return f"shell-{issue_number}" if type(issue_number) is int else "shell-unassigned"


def _call_counts_partition(issue_number):
    return f"call-counts-{issue_number}" if type(issue_number) is int else "call-counts-unassigned"


def _shell_subcommand(command):
    # shortcut: count only the leading command; split into segments if
    # usage analysis needs counts for every stage of a pipeline.
    lexer = shlex.shlex(command, posix=True, punctuation_chars="|&;<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        words = list(lexer)
    except ValueError:
        return "(unparsed)"
    if not words:
        return "(unparsed)"
    executable = Path(words[0]).name
    if re.fullmatch(r"python(?:[23](?:\.\d+)?)?", executable) and words[1:3] == ["-m", "pip"]:
        executable, words = "pip", words[2:]
    if executable == "pip" and words[1:3] == ["index", "versions"]:
        return "pip index versions"
    if executable in {"pip", "git", "npm"} and len(words) > 1 and re.fullmatch(r"[a-z][a-z0-9-]*", words[1]):
        return f"{executable} {words[1]}"
    return executable


def _partition_key(row):
    event = row.get("event")
    if event == "shell_command":
        return _shell_partition(row.get("issue_number"))
    if event == "call_counts":
        return _call_counts_partition(row.get("issue_number"))
    if (event in {"heartbeat_checkpoint", "task_stalled"} and type(row.get("issue_number")) is int
            and isinstance(row.get("directive"), str)):
        return _heartbeat_partition(row["issue_number"], row["directive"])
    if event == "spend":
        return "spend"
    if event in _SETTLED:
        return "settled"
    if event == "stall_fix_requested" and type(row.get("issue_number")) is int:
        return f"stall-fix-{row['issue_number']}"
    if event in {"lesson", "lesson_retired"} and isinstance(row.get("repo"), str):
        return _lesson_partition(row["repo"])
    if event == "review_sign_off" and type(row.get("pr_number")) is int:
        return f"review-{row['pr_number']}"
    return "events"


class TableError(Exception):
    """Required durable ledger could not be read or written."""


# Ascending Azure RowKey order is newest first. Imported rows always precede
# live rows in append order, even if the source timestamps went backwards.
_KEY_MAX = 10**20 - 1
_IO = dict(timeout=4, connection_timeout=4, read_timeout=4, retry_total=0)


def _serialize(row, key):
    if not isinstance(row, dict) or not isinstance(row.get("event"), str):
        raise ValueError("expected a ledger event object")
    text = json.dumps(row, ensure_ascii=True, allow_nan=False, sort_keys=True)
    # Azure caps strings at 64 KiB UTF-16 and entities at 1 MiB. Leave
    # room for keys and encoding overhead; never truncate an event.
    if len(text) > 400_000:
        raise ValueError("ledger event exceeds supported Table entity size")
    return {"PartitionKey": _partition_key(row), "RowKey": key,
            **{f"Payload{i // 30000:02}": text[i:i + 30000] for i in range(0, len(text), 30000)}}


def _decode(entity):
    return json.loads("".join(entity[k] for k in sorted(entity) if k.startswith("Payload")))


def table_client(url):
    """A TableClient for a ledger URL, with the same credential
    selection as TableLedger: the app's managed identity in Container
    Apps, DefaultAzureCredential elsewhere. Shared by the ledger and
    the webhook dispatch store so the construction lives once."""
    from azure.data.tables import TableClient
    from azure.identity import DefaultAzureCredential, ManagedIdentityCredential

    parsed = urlsplit(url)
    if (parsed.scheme != "https" or not re.fullmatch(r"[a-z0-9]+\.table\.core\.windows\.net", parsed.netloc)
            or not re.fullmatch(r"/[A-Za-z][A-Za-z0-9]{2,62}", parsed.path)
            or parsed.query or parsed.fragment):
        raise ValueError("expected an HTTPS Azure Storage Table URL without credentials")
    credential_type = ManagedIdentityCredential if os.environ.get("CONTAINER_APP_NAME") else DefaultAzureCredential
    return TableClient(f"https://{parsed.netloc}", parsed.path[1:],
                       credential=credential_type(**_IO), **_IO)


class TableLedger(Ledger):
    """One durable table; indexed reads and a single FIFO runtime writer."""

    def __init__(self, url, *, client=None):
        try:
            if client is None:
                client = table_client(url)
            self._client = client
            next(iter(client.list_entities(results_per_page=1, select=["RowKey"], **_IO)), None)
        except Exception as exc:
            raise TableError(f"Table startup probe failed ({type(exc).__name__}): {exc}") from exc
        self._queue = deque()
        self._worker = None
        self._failure = None
        self.wake = Event()
        self._closing = Event()
        self._last_key_time = 0

    def check(self):
        if self._failure is not None:
            raise TableError(f"Table operation failed: {self._failure}") from self._failure

    def _query(self, partition=None):
        self.check()
        try:
            if partition is None:
                yield from self._client.list_entities(**_IO)
            else:
                yield from self._client.query_entities(
                    "PartitionKey eq @partition", parameters={"partition": partition}, **_IO,
                )
        except Exception as exc:
            self._failure = exc
            self.wake.set()
            raise TableError(f"Table read failed: {exc}") from exc

    def entries(self):
        # The table is shared with the webhook dispatch store, whose
        # rows carry no Payload keys (Dec 2: 13 dispatch rows broke
        # every deploy watch — _decode does json.loads("") on them).
        # A ledger event always has at least Payload00 (_serialize),
        # so a row without one is not a ledger event: skip it
        # instead of crashing the whole read.
        return [
            _decode(entity)
            for entity in sorted(self._query(), key=lambda e: e["RowKey"], reverse=True)
            if any(key.startswith("Payload") for key in entity)
        ]

    def _newest(self, partition):
        # Azure Storage returns a partition in ascending RowKey order.
        return (_decode(entity) for entity in self._query(partition))

    def _partition(self, partition):
        return list(reversed(list(self._newest(partition))))

    def _write(self, entity):
        from azure.core.exceptions import ResourceExistsError

        try:
            self._client.create_entity(entity, **_IO)
        except ResourceExistsError:
            existing = self._client.get_entity(entity["PartitionKey"], entity["RowKey"], **_IO)
            if dict(existing) != entity:
                raise TableError("conflicting Table event at an existing key")

    def _consume(self):
        while True:
            try:
                entity, done = self._queue.popleft()
            except IndexError:
                if self._closing.is_set():
                    return
                sleep(0.02)
                continue
            try:
                self._write(entity)
            except Exception as exc:
                self._failure = exc
                self.wake.set()
            finally:
                done.set()

    def start_writer(self):
        self._worker = Thread(target=self._consume, name="table-ledger", daemon=False)
        self._worker.start()

    def close(self):
        self._closing.set()
        if self._worker is not None:
            self._worker.join()
        self.check()

    def enqueue(self, event, fields, *, acknowledge=False):
        self.check()
        if self._closing.is_set():
            raise TableError("Table writer is closed")
        row = _entry(event, fields)
        # Single producer; preserve order within the process even across
        # wall-clock adjustments. Across revisions, synchronize UTC clocks.
        self._last_key_time = max(time_ns(), self._last_key_time + 1)
        try:
            entity = _serialize(row, f"0-{_KEY_MAX - self._last_key_time:020}-{uuid4().hex}")
            if self._worker is None:
                self._write(entity)
            else:
                done = Event()
                while self._queue:
                    self.check()
                    sleep(0.02)
                self.check()
                # Atomic admission with one producer: a signal can interrupt
                # before or after append, not between mutation and notification.
                self._queue.append((entity, done))
                if acknowledge:
                    done.wait()
                    self.check()
        except TableError:
            raise
        except Exception as exc:
            raise TableError(f"Table write failed: {exc}") from exc
        return row

    def record(self, event, **fields):
        return self.enqueue(event, fields, acknowledge=True)

    def import_jsonl(self, path):
        """Import the frozen history and return the verified readback."""
        try:
            rows = _read_jsonl(path)
            entities = [_serialize(row, f"1-{_KEY_MAX - i:020}") for i, row in enumerate(rows)]
            expected = {e["RowKey"]: e for e in entities}
            for existing in self._query():
                if expected.get(existing["RowKey"]) != dict(existing):
                    raise TableError("Table contains data outside the frozen import")
            for entity in entities:
                self._write(entity)
            verified = self.entries()
            if verified != rows:
                raise TableError("Table history does not match the frozen export")
            source_spend = next((row for row in reversed(rows) if row["event"] == "spend" and _valid_spend(row)), None)
            if self.spend_entries() != ([source_spend] if source_spend is not None else []):
                raise TableError("Table spend checkpoint does not match the frozen export")
            return verified
        except TableError:
            raise
        except Exception as exc:
            raise TableError(f"Table import failed: {exc}") from exc


def build_ledger(config):
    if config.ledger_table_url:
        return TableLedger(config.ledger_table_url)
    if os.environ.get("CONTAINER_APP_NAME"):
        raise TableError("CREW_LEDGER_TABLE_URL is required; no local fallback")
    return Ledger(config.ledger_path)


_review_ledger = ContextVar("review_ledger", default=None)


@contextmanager
def use_review_ledger(ledger):
    token = _review_ledger.set(ledger)
    try:
        yield
    finally:
        _review_ledger.reset(token)


def review_ledger(path=None):
    return _review_ledger.get() or Ledger(path or os.environ.get("CREW_LEDGER_PATH", "crew-ledger.jsonl"))
