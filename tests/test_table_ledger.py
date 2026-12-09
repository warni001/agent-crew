"""Offline Table ledger contract, including runtime shutdown."""
import asyncio
import json
import os
import subprocess
import sys
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from unittest.mock import AsyncMock, Mock

import pytest
from agent_framework import AgentResponse, Content, Message
from azure.core.exceptions import ResourceExistsError

from crew import __main__ as main
from crew import orchestration as flow
from crew.ledger import Ledger, TableError, TableLedger, build_ledger, use_review_ledger
from test_sequential import FakeAgent, _pair_response

URL = 'https://example.table.core.windows.net/CrewLedgerEvents'


class FakeTable:
    def __init__(self):
        self.rows = {}
        self.partitions = []

    def list_entities(self, *, select=None, **_):
        yield from sorted(self.rows.values(), key=lambda row: (row['PartitionKey'], row['RowKey']))

    def query_entities(self, query_filter, *, parameters, **_):
        assert query_filter == 'PartitionKey eq @partition'
        partition = parameters['partition']
        self.partitions.append(partition)
        yield from (row for row in self.list_entities() if row['PartitionKey'] == partition)

    def create_entity(self, entity, **_):
        key = entity['PartitionKey'], entity['RowKey']
        if key in self.rows:
            raise ResourceExistsError('exists')
        self.rows[key] = entity

    def get_entity(self, partition, key, **_):
        return self.rows[partition, key]


def _tool_exchange(call_id, name, arguments, result):
    call = Content.from_function_call(call_id, name, arguments=json.dumps(arguments))
    reply = Content.from_function_result(call_id, result=result)
    return [Message(role='assistant', contents=[call]), Message(role='tool', contents=[reply])]


def test_builder_shell_audit_survives_table_reopen(tmp_path, monkeypatch):
    monkeypatch.setattr(flow, 'spent_usd', lambda: 0.0)

    async def invoke():
        shell = flow.tools.build_builder_shell(workdir=str(tmp_path)).as_function().func
        denied = await shell('echo hello')
        allowed = await shell('ls missing-path')
        assert int(allowed.rsplit('exit_code: ', 1)[-1]) != 0
        messages = _tool_exchange('deny', 'run_shell', {'command': 'echo hello'}, denied)
        messages.extend(_tool_exchange('allow', 'run_shell', {'command': 'ls missing-path'}, allowed))
        roles = {'planner': FakeAgent([_pair_response()]),
                 'builder': FakeAgent([AgentResponse(messages=messages)])}
        review = flow.ReviewAttempt('crew/task-371', issue_number=371)
        config = main.CrewConfig(deadline_iso='2099-01-01T00:00:00Z')
        await flow.run_task(roles, '[prepare] audit shell results', config, review=review)

    client = FakeTable()
    ledger = TableLedger(URL, client=client)
    ledger.start_writer()
    try:
        with use_review_ledger(ledger), pytest.raises(flow.TaskStalled, match='outcome: tool_blocked') as stalled:
            asyncio.run(invoke())
        assert stalled.value.reason == 'builder_failed'
        assert 'denied command: echo hello' in str(stalled.value)
    finally:
        ledger.close()
    reopened = TableLedger(URL, client=client)
    rows = reopened.shell_commands(371)
    assert [(row['command'], row['decision']) for row in rows] == [
        ('echo hello', 'deny'), ('ls missing-path', 'allow'),
    ]
    assert rows[0]['reason'] == 'command does not match allowlist'
    assert 'reason' not in rows[1]
    for row in rows:
        assert row['issue_number'] == 371
        assert datetime.fromisoformat(row['ts']).utcoffset() == timedelta(0)
        assert row.keys() <= {'event', 'ts', 'issue_number', 'command', 'decision', 'reason'}
    assert reopened.shell_command_counts(371) == {'ls': 1}
    assert reopened.shell_commands(372) == []
    # Both issue partitions must be queried; trace order and repeats are incidental.
    assert {'shell-371', 'shell-372'} <= set(client.partitions)


def test_shell_audit_dedup_does_not_hide_routing_diagnostic(tmp_path):
    messages = _tool_exchange('same', 'run_shell', {'command': 'pwd'}, 'exit_code: 0')
    messages.append(Message(role='tool', contents=[Content.from_function_result(
        'same', result='Command rejected by policy: denied',
    )]))
    response = AgentResponse(messages=messages)
    config = main.CrewConfig(ledger_path=str(tmp_path / 'ledger.jsonl'))

    flow._record_shell_outcomes(response, config, 371)

    assert Ledger(config.ledger_path).shell_command_counts(371) == {'pwd': 1}
    assert len(Ledger(config.ledger_path).shell_commands(371)) == 1
    name, detail = flow._tool_blocked(response)
    assert name == 'run_shell'
    assert 'denied command: pwd' in detail


def test_repair_shell_audit_and_counts_in_jsonl(tmp_path, monkeypatch):
    monkeypatch.setattr(flow, '_check_delivery_limits', Mock())
    config = main.CrewConfig(ledger_path=str(tmp_path / 'ledger.jsonl'))
    ledger = Ledger(config.ledger_path)
    ledger.record('shell_command', issue_number=372, command='pwd', decision='allow')
    ledger.record('shell_command', issue_number=None, command='pwd', decision='allow')
    review = flow.ReviewAttempt('crew/task-371', issue_number=371, target=Mock(number=42, head='old'))
    monkeypatch.setattr(flow, '_verify_builder_pr', Mock(return_value=Mock(number=42, head='new')))
    monkeypatch.setattr(flow, '_wait_for_checks', AsyncMock(return_value=[]))
    secret = 'ghp_' + 'a' * 36
    url = 'https://user:password@example.com/?sig=signature'
    exchanges = [
        ('run_shell', {'command': 'pip index versions alpha'}, 'exit_code: 0'),
        ('run_shell', {'command': 'python -m pip index versions beta'}, 'exit_code: 1'),
        ('run_shell', {'command': 'python3 -m pip index versions gamma | head'},
         'Command rejected by policy: printed output\nexit_code: 0'),
        ('run_shell', {'command': f'pip index versions delta {url}'},
         f'Command rejected by policy: blocked {url} {secret}'),
        ('run_shell', {'command': 'pwd'}, 'Error: Function failed. Exception: sandbox transport failed'),
        ('read_file', {'path': 'a.py'}, 'exit_code: 0'),
    ]
    messages = []
    for i, (name, args, result) in enumerate(exchanges):
        messages.extend(_tool_exchange(str(i), name, args, result))
    missing_call, orphan_reply = _tool_exchange('missing', 'run_shell', {'command': 'pwd'}, 'exit_code: 0')
    messages.extend((missing_call, Message(role='tool', contents=[
        Content.from_function_result('orphan', result=orphan_reply.contents[0].result),
    ])))
    response = AgentResponse(messages=messages)
    agent = Mock(run=AsyncMock(return_value=response))
    assert asyncio.run(flow._repair_pr(config, agent, None, review, [], ['repair'])) is response

    reopened = Ledger(config.ledger_path)
    assert reopened.shell_command_counts(371) == {'pip index versions': 3}
    assert reopened.shell_command_counts(371, decision='deny') == {'pip index versions': 1}
    assert reopened.shell_command_counts(372) == reopened.shell_command_counts(None) == {'pwd': 1}
    rows = reopened.shell_commands(371)
    # Round-trip kept every row exactly once: the multiset of commands
    # is the four recorded, no loss and no duplication.
    assert Counter(row["command"] for row in rows) == Counter([
        "pip index versions alpha",
        "python -m pip index versions beta",
        "python3 -m pip index versions gamma | head",
        "pip index versions delta https://<redacted>@example.com/?<redacted>",
    ])
    assert rows[-1]['command'] == 'pip index versions delta https://<redacted>@example.com/?<redacted>'
    assert rows[-1]['reason'] == 'blocked https://<redacted>@example.com/?<redacted> <redacted>'


def test_import_repeats_and_indexes_preserve_append_order(tmp_path):
    repo = main.CrewConfig.repo
    data = [dict(event='spend', usd=151, ts='later'),
            dict(event='task_finished', task='done', outputs=['💡' * 5000]),
            dict(event='spend', usd=190, ts='earlier', by_model={'example': {'input': 5}}),
            dict(event='review_sign_off', pr_number=8, verdict='approved', notes='notes')]
    path = tmp_path / 'export.jsonl'
    path.write_text(''.join(json.dumps(row) + '\n' for row in data))
    client = FakeTable()
    ledger = TableLedger(URL, client=client)
    assert ledger.import_jsonl(path) == ledger.import_jsonl(path) == data
    assert ledger.spend_entries() == [data[2]]
    assert ledger.sign_offs(8) == [data[3]]
    # The settled read is gone: only spend and review partitions are
    # queried during the import verification now.
    assert set(client.partitions) <= {"spend", "review-8"}
    ledger.record_lesson(repo, 'example', 'Correction', 'Reason')
    reopened = TableLedger(URL, client=client)
    assert reopened.active_lessons(repo)[0]['correction'] == 'Correction'
    reopened.retire_lesson(repo, 'example', 'Superseded')
    assert ledger.active_lessons(repo) == []
    with pytest.raises(TableError, match='outside the frozen import'):
        ledger.import_jsonl(path)


def test_entries_skips_dispatch_rows_without_payload():
    # The webhook dispatch store shares the ledger table; its rows
    # carry Done/Issue/Sequence and no Payload keys. entries() must
    # skip them instead of crashing the whole read in _decode
    # (Dec 2: 13 dispatch rows failed every deploy watch with
    # json.loads("") — "Expecting value: line 1 column 1 (char 0)").
    client = FakeTable()
    ledger = TableLedger(URL, client=client)
    ledger.record('spend', usd=5)
    client.rows[('dispatch', '038764e4-d9b7-53f4-947a-ecfe3f71cffd')] = {
        'PartitionKey': 'dispatch',
        'RowKey': '038764e4-d9b7-53f4-947a-ecfe3f71cffd',
        'Done': 'True', 'Issue': '228', 'Sequence': '8',
    }
    assert {row['event'] for row in ledger.entries()} == {'spend'}


def test_heartbeat_checkpoint_survives_table_reopen():
    client = FakeTable()
    ledger = TableLedger(URL, client=client)
    key = dict(issue_number=42, directive="[heartbeat pr 7 until 2099-01-01T18:00:00Z]")
    waiting = ledger.record("heartbeat_checkpoint", **key, phase="waiting", baseline={"state": "OPEN"})
    reopened = TableLedger(URL, client=client)
    assert reopened.heartbeat_checkpoint(**key) == waiting
    released = reopened.record("heartbeat_checkpoint", **key, phase="released",
                               baseline=waiting["baseline"], observed={"state": "MERGED"})
    assert TableLedger(URL, client=client).heartbeat_checkpoint(**key) == released
    assert reopened.heartbeat_checkpoint(43, key["directive"]) is None
    assert reopened.heartbeat_checkpoint(42, key["directive"].replace("pr 7", "pr 8")) is None
    assert client.partitions[0].startswith("heartbeat-42-")
    assert client.partitions[0] == client.partitions[1]
    assert len(set(client.partitions)) == 3


def test_startup_and_restored_stop(monkeypatch, caplog):
    monkeypatch.setenv('CONTAINER_APP_NAME', 'crew')
    with pytest.raises(TableError, match='CREW_LEDGER_TABLE_URL'):
        build_ledger(main.CrewConfig())
    client = FakeTable()
    ledger = TableLedger(URL, client=client)
    ledger.record('spend', usd=190)
    monkeypatch.setattr(main, 'build_ledger', lambda _: ledger)
    monkeypatch.setattr(main.CrewConfig, 'from_env', lambda: main.CrewConfig(
        azure_openai_endpoint='https://example.openai.azure.com', deadline_iso='2099-01-01T00:00:00Z'))
    poll = Mock()
    monkeypatch.setattr(main, '_poll_tasks', poll)
    try:
        assert main.main([]) == 0
        poll.assert_not_called()
        assert '$190.00' in caplog.text or main.spent_usd() == 190
    finally:
        main.reset_spend()
        main.TRACKER.on_milestone = None


def test_failed_probe_and_worker_failure():
    client = FakeTable()
    with pytest.raises(TableError, match='startup probe'):
        TableLedger(URL, client=Mock(list_entities=Mock(side_effect=OSError('denied'))))
    ledger = TableLedger(URL, client=client)
    client.create_entity = Mock(side_effect=OSError('offline'))
    ledger.start_writer()
    ledger.enqueue('task_started', {})
    assert ledger.wake.wait(2)
    with pytest.raises(TableError, match='offline'):
        ledger.close()


def test_sigterm_drains_active_and_queued_events(tmp_path):
    # The fake persists entity JSON to disk, which the parent opens independently.
    child = '''
import asyncio, json, sys, time
from pathlib import Path
from crew import __main__ as main
from crew.ledger import TableLedger
root = Path(sys.argv[1])
class Client:
    def list_entities(self, **kw): return iter(())
    def query_entities(self, *args, **kw): return iter(())
    def create_entity(self, entity, **kw):
        if json.loads(entity['Payload00'])['event'] == 'task_started':
            (root / 'writing').touch()
            while not (root / 'release').exists(): time.sleep(.02)
        with (root / 'data').open('a') as stream:
            stream.write(json.dumps(entity) + '\\n')
ledger = TableLedger(sys.argv[2], client=Client())
main.build_ledger = lambda config: ledger
main.ensure_task_branch = lambda branch, path: branch
main.build_roles = lambda config: {}
async def active(*args, **kw):
    while not (root / 'writing').exists(): await asyncio.sleep(.02)
    ledger.enqueue('audit', {'detail': 'queued'})
    (root / 'active').touch()
    await asyncio.Future()
main.run_task = active
raise SystemExit(main.main(['active task']))
'''
    env = dict(os.environ, AZURE_OPENAI_ENDPOINT='https://example.openai.azure.com',
               CREW_DEADLINE='2099-01-01T00:00:00Z')
    with subprocess.Popen([sys.executable, '-c', child, str(tmp_path), URL], env=env) as proc:
        try:
            import time
            until = time.monotonic() + 10
            while not (tmp_path / 'active').exists() and time.monotonic() < until:
                assert proc.poll() is None
                time.sleep(.02)
            assert (tmp_path / 'active').exists()
            proc.terminate()
            (tmp_path / 'release').touch()
            assert proc.wait(timeout=10) == 0
        finally:
            if proc.poll() is None:
                proc.kill()
    client = FakeTable()
    for line in (tmp_path / 'data').read_text().splitlines():
        client.create_entity(json.loads(line))
    rows = TableLedger(URL, client=client).entries()
    assert [row['event'] for row in rows] == ['task_started', 'audit', 'spend']
