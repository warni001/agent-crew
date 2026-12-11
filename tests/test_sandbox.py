"""Builder tools must fail closed outside an active sandbox."""
import asyncio
import inspect
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from conftest import prescribing_audit
from crew import orchestration as flow, sandbox, sandbox_worker, tools
from test_sequential import FakeAgent, _text_response, _tool_response

from crew.config import CrewConfig
from crew.roles import build_roles


def test_builder_read_cannot_open_parent_ledger(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'crew-ledger.jsonl').write_text('fake parent ledger')
    monkeypatch.setenv('REVIEWER_GITHUB_TOKEN', 'fake parent reviewer')
    roles = build_roles(CrewConfig(foundry_project_endpoint='https://example.openai.azure.com'))
    read = next(t for t in roles['builder'].default_options['tools'] if t.name == 'read_file')

    async def invoke():
        result = read.func(path='crew-ledger.jsonl')
        if inspect.isawaitable(result):
            await result

    with pytest.raises(RuntimeError, match='no active builder sandbox'):
        asyncio.run(invoke())


@pytest.mark.parametrize('missing', ['sandbox_settings', 'signing_key',
                                     'azure_subscription_id', 'azure_resource_group'])
def test_missing_sandbox_configuration_stalls_before_service_calls(monkeypatch, missing):
    settings = dict(azure_subscription_id='sub-1', azure_resource_group='rg-agent-crew')
    if missing != 'sandbox_settings':
        settings.update(sandbox_job_name='ca-agent-crew-sandbox',
                        sandbox_mailbox_url='https://example.blob.core.windows.net/sandbox',
                        github_app_id='123', github_app_installation_id='456')
    settings.pop(missing, None)
    if missing in {'sandbox_settings', 'signing_key'}:
        monkeypatch.delenv('CREW_GITHUB_APP_PRIVATE_KEY', raising=False)
    else:
        monkeypatch.setenv('CREW_GITHUB_APP_PRIVATE_KEY', 'fake signing key')
    config = CrewConfig(deadline_iso='2099-01-01T00:00:00Z', **settings)

    class Roles(dict):
        open_builder = staticmethod(sandbox.open_sandbox)

    builder = Mock(run=AsyncMock())
    roles = Roles(planner=FakeAgent([_text_response('plan')]), builder=builder)
    monkeypatch.setattr(flow, '_plan_read_problem', Mock(return_value=None))
    monkeypatch.setattr(sandbox.Path, 'read_text', Mock(return_value='a' * 40))
    monkeypatch.setattr(tools, '_run', Mock(return_value='b' * 40))
    credential = Mock()
    blob_service = Mock()
    mint = Mock()
    start = Mock()
    monkeypatch.setattr(sandbox, 'DefaultAzureCredential', credential)
    monkeypatch.setattr(sandbox, 'BlobServiceClient', blob_service)
    monkeypatch.setattr(sandbox, 'github_token', mint)
    monkeypatch.setattr(sandbox.jobs, 'start_job', start)
    monkeypatch.setattr(sandbox.httpx, 'delete', revoke := Mock())

    with pytest.raises(flow.TaskStalled, match='missing or invalid sandbox settings') as stalled:
        asyncio.run(flow.run_task(roles, 'Make a change', config,
                                  review=flow.ReviewAttempt('crew/task-7')))
    assert stalled.value.reason == 'sandbox_unavailable'
    for call in (builder.run, credential, blob_service, mint, start, revoke):
        call.assert_not_called()


@pytest.mark.parametrize('mode', ['repair', 'repair-failed', 'repair-preserve-error', 'broken', 'no-edit'])
def test_sandbox_lifecycle_through_shipping(monkeypatch, tmp_path, mode):
    from crew.ledger import Ledger
    from test_ship import snapshot

    branch, old, new = 'crew/task-7', 'a' * 40, 'b' * 40
    ledger = Ledger(tmp_path / 'ledger.jsonl')
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso='2099-01-01T00:00:00Z')
    events = []
    worker = sandbox.Sandbox(None, Mock(), Mock())
    async def receive(message_id, timeout):
        request = json.loads(worker.request.upload_blob.call_args.args[0])
        if request['operation'] == 'preserve':
            raise OSError('checkpoint transport interrupted')
        assert request['operation'] == 'status'
        return dict(ok=True, text=next(heads))

    heads = iter([old, new])
    worker.receive = AsyncMock(side_effect=receive)
    if mode in ('repair', 'repair-failed', 'repair-preserve-error'):
        preserve_calls = {"n": 0}
        async def preserve(task_branch):
            assert task_branch == branch
            events.append('preserve')
            preserve_calls["n"] += 1
            # In repair-preserve-error the checkpoint push succeeds and
            # only the final preservation fails, so the repair still
            # runs and the failure is contained at teardown (issue
            # #451: the audit needs a preserved snapshot to judge
            # from, so a checkpoint failure here would stall the run
            # as insufficient evidence instead).
            if mode == 'repair-preserve-error' and preserve_calls["n"] > 1:
                raise RuntimeError('checkpoint transport interrupted')
            return dict(branch=branch, head_sha=new, outcome='pushed')
        worker.preserve = preserve
    if mode == 'broken':
        worker.request.upload_blob.side_effect = OSError('fake transport failure')

    @asynccontextmanager
    async def start(config, task_branch):
        assert task_branch == branch
        events.append('start')
        marker = sandbox._ACTIVE.set(worker)
        try:
            yield worker
        finally:
            sandbox._ACTIVE.reset(marker)
            events.append('stop')

    class Roles(dict):
        open_builder = staticmethod(start)

    class Builder(FakeAgent):
        async def run(self, messages, *, session):
            response = await super().run(messages, session=session)
            if mode == 'broken':
                # The framework may swallow the tool's exception; the gate must not.
                with pytest.raises(sandbox.SandboxUnavailable):
                    await worker.call('run_shell', {'command': 'pwd'})
            if mode in ('repair-failed', 'repair-preserve-error') and len(self.calls) == 3:
                raise ValueError('repair failed after edits')
            return response

    async def approve(**kwargs):
        head = tools._review_context.get().target.head
        events.append(head)
        ledger.record('review_sign_off', pr_number=42, head_sha=head, verdict='approved')
        return _text_response('approved')

    def view(repo, pr, fields):
        head = worker.head or old
        return dict(snapshot(head, armed=False), headRefName=branch)

    def gh(cmd, **kwargs):
        if cmd[0] == 'git':
            # The snapshot fetch/show path (issue #451) answers git
            # through the same transport as gh in this fake: the
            # checkpoint's objects are present, and there is no
            # readable content in the snapshot, so the audit judges
            # from an empty evidence set and the prescribing audit
            # drives the re-plan.
            if cmd[1] == 'fetch':
                return ''
            if cmd[1] == 'cat-file':
                return ''
            if cmd[1] in ('show', 'ls-tree'):
                raise tools._CommandFailed(' '.join(cmd), '')
            return ''
        assert cmd[:4] == ['gh', 'api', '--hostname', 'github.com']
        assert cmd[4].endswith(f'compare/main...{worker.head}')
        return '1'

    monkeypatch.setattr(flow, '_plan_read_problem', Mock(return_value=None))
    monkeypatch.setattr(tools, '_pr_view', view)
    monkeypatch.setattr(tools, '_run', gh)
    pr_calls = {"n": 0}

    def list_open_prs(repo, head=""):
        # Entry routing (issue #482) consults the lookup before the
        # first model turn: no PR is open at entry — the builder
        # creates PR #42 later, and the builder's verification sees
        # it. The first call is the entry one; the rest are the
        # builder's.
        pr_calls["n"] += 1
        return "[]" if pr_calls["n"] == 1 else '[{"number":42}]'

    monkeypatch.setattr(tools, 'list_open_prs', list_open_prs)
    monkeypatch.setattr(tools, '_ship_findings', Mock(
        side_effect=[['CI failure'], []] if mode.startswith('repair') else [[]],
    ))
    monkeypatch.setattr(tools, 'merge_pr', arm := Mock(return_value='PR_node'))
    monkeypatch.setattr(flow, '_watch_auto_merge', AsyncMock(return_value=[]))
    builder = Builder([_text_response(''), _tool_response('pushed'), _tool_response('repaired')])
    # Two planner replies: the builder's first turn is empty, so
    # the router re-plans and the builder acts on the revised plan.
    roles = Roles(planner=FakeAgent([_text_response('plan'), _text_response('revised plan')]),
                  builder=builder,
                  reviewer=Mock(run=approve), merger=Mock())
    review = flow.ReviewAttempt(branch)
    task = 'Merge PR #42' if mode == 'no-edit' else 'Make a change'
    if mode == 'broken':
        with pytest.raises(flow.TaskStalled) as stalled:
            asyncio.run(flow.run_task(roles, task, config, review=review, audit=prescribing_audit()))
        assert stalled.value.reason == 'sandbox_unavailable'
        assert events == ['start', 'stop']
        assert review.preservation['head_sha'] is None
        assert review.preservation['outcome'] == 'failed'
        # One builder attempt, then the sandbox failure stopped the run:
        # no retry after a sandbox failure.
        assert len(builder.calls) == 1
        arm.assert_not_called()
    elif mode in ('repair-failed', 'repair-preserve-error'):
        with pytest.raises(ValueError, match='repair failed after edits'):
            asyncio.run(flow.run_task(roles, task, config, review=review, audit=prescribing_audit()))
        assert events == ['start', 'preserve', old, 'preserve', 'stop']
        if mode == 'repair-preserve-error':
            assert review.preservation['head_sha'] is None
            assert review.preservation['outcome'] == 'failed'
        else:
            assert review.preservation['head_sha'] == new
            assert review.preservation['outcome'] == 'pushed'
        arm.assert_not_called()
    else:
        outputs = asyncio.run(flow.run_task(roles, task, config, review=review, audit=prescribing_audit()))
        assert 'GitHub confirmed' in str(outputs[-1])
        if mode == 'repair':
            # The checkpoint after the empty turn pushes now, so it
            # appears as a preserve event (issue #451: the audit
            # needs the checkpoint). The success path has no final
            # preservation — that runs on failure/teardown only.
            assert events == ['start', 'preserve', old, new, 'stop']
            # Three builder turns (empty, build, repair) on two
            # sessions: each new builder invocation gets a fresh
            # session, and the repair reuses the build's session.
            assert len(builder.calls) == 3
            # The replacement build gets a fresh session; the repair reuses it.
            assert builder.sessions[0] is not builder.sessions[1]
            assert builder.sessions[2] is builder.sessions[1]
            arm.assert_called_once_with(config.repo, 42, new)
        else:
            assert events == [old] and not builder.calls
            arm.assert_called_once_with(config.repo, 42, old)


@pytest.mark.parametrize('mode', ['red', 'retry-red', 'audit-interrupted', 'retry-exception',
                                  'no-pr', 'exception', 'timeout', 'rejected',
                                  'protected-history', 'ignored-history', 'negated-history',
                                  'wrong-origin', 'unchanged', 'pr-check-error',
                                  'repair-inherited-workflow', 'repair-restored-workflow',
                                  'repair-unverified-origin'])
def test_preserves_failed_builder_work_before_teardown(monkeypatch, tmp_path, mode):
    branch = 'crew/task-7'
    ref = f'refs/heads/{branch}'
    origin = str(tmp_path / 'origin.git')
    work = tmp_path / 'checkout'
    work.mkdir()
    monkeypatch.chdir(work)

    def git(*args):
        return tools._run(['git', *args])

    git('init', '--bare', origin)
    git('init', '-b', branch)
    git('config', 'user.name', 'Offline Test')
    git('config', 'user.email', 'test@example.com')
    git('remote', 'add', 'origin', origin)
    Path('.gitignore').write_text('ignored\n*.cache\n!keep.cache\n')
    Path('example.txt').write_text('original\n')
    repair = mode.startswith('repair-')
    post_check = repair or mode == 'pr-check-error'
    workflow = Path('.github/workflows/ci.yml')
    if repair:
        workflow.parent.mkdir(parents=True)
        workflow.write_text('name: original\n')
    git('add', '.')
    git('commit', '-m', 'start')
    initial = git('rev-parse', 'HEAD')
    git('push', 'origin', f'{initial}:refs/heads/main')
    if repair:
        git('fetch', 'origin', 'refs/heads/main:refs/remotes/origin/main')
    if mode == 'rejected':
        git('push', 'origin', f'{initial}:{ref}')
        # Make the task branch diverge without changing the builder checkout.
        tree = git('rev-parse', 'HEAD^{tree}')
        other = git('commit-tree', tree, '-p', initial, '-m', 'parallel work')
        git('push', 'origin', f'{other}:{ref}')

    open_pr = Mock(side_effect=AssertionError('must not open a PR'))
    operations = {
        'open_pr': open_pr,
        'preserve': lambda: sandbox_worker._preserve_work(branch, initial, origin),
    }
    worker = sandbox.Sandbox(None, Mock(), Mock())

    async def receive(message_id, timeout):
        request = json.loads(worker.request.upload_blob.call_args.args[0])
        return await sandbox_worker.execute(request, operations, branch)

    worker.receive = receive
    seen = []

    @asynccontextmanager
    async def start(config, task_branch):
        assert task_branch == branch
        marker = sandbox._ACTIVE.set(worker)
        try:
            yield worker
        finally:
            sandbox._ACTIVE.reset(marker)
            seen.append(git('ls-remote', origin, ref).partition('\t')[0])
            if mode == 'repair-inherited-workflow':
                assert review.preservation['outcome'] == 'pushed'
                assert seen[-1] == review.preservation['head_sha']
                assert tools._run(['git', f'--git-dir={origin}', 'show', f'{ref}:{workflow}'],
                                  raw_stdout=True) == upstream_workflow
                assert git(f'--git-dir={origin}', 'show', f'{ref}:notes.txt') == 'uncommitted repair'

    class Roles(dict):
        open_builder = staticmethod(start)

    attempts = 0
    upstream_workflow = 'name: on main\n'

    async def build(**kwargs):
        nonlocal attempts
        attempts += 1
        if post_check:
            if attempts == 1:
                Path('example.txt').write_text('committed\n')
                git('commit', '-am', 'initial task work')
                git('push', 'origin', f'HEAD:{ref}')
                return _tool_response('initial PR already open')
            if attempts == 2:
                # Advance main after the build, without updating the local
                # origin/main tracking ref when the repair fetches the tip.
                git('checkout', '--detach', initial)
                workflow.write_text(upstream_workflow)
                git('commit', '-am', 'upstream CI change')
                git('push', origin, 'HEAD:refs/heads/main')
                # The push updates the local origin/main tracking ref as a
                # side effect; restore it so the test observes the
                # repair's fetch, not the mock's push.
                git('update-ref', 'refs/remotes/origin/main', initial)
                git('checkout', branch)
                git('fetch', '--refmap=', 'origin', 'refs/heads/main')
                git('merge', '--no-commit', 'FETCH_HEAD')
                if mode == 'repair-restored-workflow':
                    git('restore', '--source=HEAD', '--staged', '--worktree', str(workflow))
                git('commit', '-m', 'merge main during repair')
                Path('notes.txt').write_text('uncommitted repair\n')
                if mode == 'repair-unverified-origin':
                    git('remote', 'set-url', '--push', 'origin', origin)
                    git('remote', 'set-url', 'origin', str(tmp_path / 'other.git'))
        elif attempts == 1 and mode != 'unchanged':
            Path('example.txt').write_text('committed\n')
            git('commit', '-am', 'partial work')
            Path('notes.txt').write_text('uncommitted\n')
            Path('ignored').write_text('not for Git\n')
            git('add', '-f', 'ignored')
            workflows = Path('.github/workflows')
            workflows.mkdir(parents=True)
            (workflows / 'do-not-push.yml').touch()
            git('add', '.github')
            if mode == 'protected-history':
                git('commit', '-m', 'protected changes')
                git('revert', '--no-edit', 'HEAD')
            elif mode in ('ignored-history', 'negated-history'):
                artifact = 'scratch\nartifact.cache' if mode == 'ignored-history' else 'keep.cache'
                Path(artifact).write_text('temporary output\n')
                git('add', '-f', '--', artifact)
                git('commit', '-m', 'add artifact', '--', artifact)
                git('rm', '--', artifact)
                git('commit', '-m', 'remove artifact', '--', artifact)
            elif mode == 'wrong-origin':
                git('remote', 'set-url', '--push', 'origin', str(tmp_path / 'other.git'))
        if mode in ('retry-red', 'retry-exception') and attempts == 2:
            assert git('diff', '--cached', '--name-only').splitlines() == [
                '.github/workflows/do-not-push.yml', 'ignored',
            ]
            assert Path('ignored').read_text() == 'not for Git\n'
            Path('notes.txt').write_text('retry work\n')
            git('commit', '-m', 'retry work', '--', 'notes.txt')
            if mode == 'retry-exception':
                Path('notes.txt').write_text('fallback work\n')
                raise ValueError('retry raised after edits')
        if mode in ('red', 'retry-red', 'audit-interrupted', 'retry-exception') or (repair and attempts > 1):
            tools._pytest_failures.get().add('tests/test_example.py::test_red')
        if mode == 'exception':
            raise ValueError('builder raised after edits')
        if mode == 'timeout':
            raise asyncio.CancelledError
        return _tool_response('incomplete')

    review_pr = Mock()
    arm = Mock()
    if post_check:
        def verify_pr(repo, task_branch):
            assert task_branch == branch
            return tools.TaskPR(branch, 42, git('rev-parse', 'HEAD'))

        verify = Mock(side_effect=verify_pr)
        monkeypatch.setattr(tools.TaskPR, 'verify', Mock())
        async def check_error(*args):
            Path('notes.txt').write_text('work at check failure\n')
            raise RuntimeError('could not read PR checks')

        checks = (AsyncMock(side_effect=check_error) if mode == 'pr-check-error'
                  else AsyncMock(return_value=['CI failure']))
        monkeypatch.setattr(flow, '_wait_for_checks', checks)
        monkeypatch.setattr(flow, '_run_reviewer', review_pr)
        monkeypatch.setattr(tools, 'merge_pr', arm)
    else:
        verify = Mock(side_effect=flow.BuilderPRNotReady('no open task PR'))
    monkeypatch.setattr(flow, '_verify_builder_pr', verify)
    monkeypatch.setattr(flow, '_plan_read_problem', Mock(return_value=None))
    question = _text_response(
        'Files: []\n'
        'Question: Should the run keep retrying after this builder failure?\n'
        'Options: keep retrying; stop\n'
        'Recommendation: stop, because the failure is recorded')
    class Planner(FakeAgent):
        async def run(self, messages, *, session):
            if mode in ('repair-inherited-workflow', 'pr-check-error') and self.calls:
                remote = git('ls-remote', origin, ref).partition('\t')[0]
                expected = ('uncommitted repair' if repair else 'work at check failure')
                assert git(f'--git-dir={origin}', 'show', f'{remote}:notes.txt') == expected
            return await super().run(messages, session=session)

    roles = Roles(planner=Planner([_text_response('plan'), question]), builder=Mock(run=build),
                  reviewer=Mock(), merger=Mock())
    review = flow.ReviewAttempt(branch)
    config = CrewConfig(deadline_iso='2099-01-01T00:00:00Z')
    audit_heads = []

    async def audit(*args, **kwargs):
        if mode in ('red', 'retry-red', 'audit-interrupted', 'retry-exception'):
            remote = git('ls-remote', origin, ref).partition('\t')[0]
            assert remote == git('rev-parse', 'HEAD')
            audit_heads.append(remote)
        if mode == 'audit-interrupted':
            # Bypass run_task's exception/cancellation preservation fallback.
            raise BaseException('batch interrupted before settlement')
        # A null audit stalls the run as insufficient evidence (issue
        # #451), so this audit prescribes: the test drives the
        # re-plan and the planner's question, not the audit itself.
        return {
            "verdict": {
                "test_follows_goal": False,
                "behavior_concrete": True,
                "summary": "the test fails on the worker's tree, not the goal",
            },
            "prescription": {"change": "fix the test", "owner": "test"},
        }

    diagnosis_heads = []

    async def diagnose(*args, **kwargs):
        diagnosis_heads.append(git('ls-remote', origin, ref).partition('\t')[0])

    if mode in ('retry-red', 'retry-exception'):
        roles['planner'].replies[1] = _text_response('revised plan')
    error = {'exception': ValueError, 'retry-exception': ValueError,
             'audit-interrupted': BaseException, 'timeout': asyncio.CancelledError}.get(mode, flow.TaskStalled)
    with pytest.raises(error) as failure:
        task = '[prepare] Make a change' if post_check else 'Make a change'
        asyncio.run(flow.run_task(roles, task, config, review=review,
                                  audit=None if mode == 'rejected' else audit, diagnose=diagnose))
    if mode == 'pr-check-error':
        assert failure.value.reason == 'planner_question' and attempts == 1
        assert review.builder_checkpoints
        assert all(row['outcome'] == 'pushed' for row in review.builder_checkpoints)
        assert review.builder_checkpoints[0]['head_sha'] in seen
        review_pr.assert_not_called()
        arm.assert_not_called()
        return
    if mode == 'audit-interrupted':
        assert str(failure.value) == 'batch interrupted before settlement'
        assert review.preservation is None
        assert git('rev-parse', 'HEAD') in seen
        assert set(seen) == set(audit_heads)
        return
    if mode in ('retry-red', 'retry-exception'):
        assert attempts == 2
        # Repeated observations are fine; reject auditing a second head before teardown.
        assert len(set(audit_heads)) == 1
        if mode == 'retry-red':
            assert failure.value.reason == 'task_loop_detected'
            assert diagnosis_heads == seen
            assert {audit_heads[0], seen[0]} <= {row['head_sha'] for row in review.builder_checkpoints}
        else:
            assert str(failure.value) == 'retry raised after edits'
            assert set(audit_heads) <= {row['head_sha'] for row in review.builder_checkpoints}
        assert review.preservation['head_sha'] in seen
        assert seen[0] != audit_heads[0]
        expected = 'retry work' if mode == 'retry-red' else 'fallback work'
        assert git('show', f'{seen[0]}:notes.txt') == expected
        roles['reviewer'].run.assert_not_called()
        roles['merger'].run.assert_not_called()
        return
    if mode == 'red' or repair:
        # The router re-plans on the builder failure, and the
        # planner's question escalation stalls the run. The pytest
        # failure is in the re-plan evidence (the planner's second
        # call), not the stall detail.
        assert failure.value.reason == 'planner_question' and attempts == (2 if repair else 1)
        if repair:
            # The repair failed on CI blockers; the re-plan evidence
            # names the blockers, and the pytest failure is in the
            # run-level set, not the evidence.
            assert any('still has blockers' in (m.text or '') for m in roles['planner'].calls[1])
        else:
            assert any('tests/test_example.py::test_red' in (m.text or '') for m in roles['planner'].calls[1])
        if repair:
            verify.assert_called()
            flow._wait_for_checks.assert_awaited()
            review_pr.assert_not_called()
            arm.assert_not_called()
        else:
            verify.assert_not_called()
    elif mode in ('exception', 'timeout'):
        if mode == 'exception':
            assert str(failure.value) == 'builder raised after edits'
        verify.assert_not_called()
    elif mode == 'rejected':
        assert failure.value.reason == 'builder_no_pr'
        assert 'no open task PR' in str(failure.value)
        assert review.builder_checkpoints
        assert all(row['outcome'] == 'failed' for row in review.builder_checkpoints)
        verify.assert_called_once()
    elif mode in ('protected-history', 'ignored-history', 'wrong-origin'):
        # The checkpoint push fails by design in these modes, so the
        # worker snapshot is never preserved and the audit has no
        # evidence to judge from: the run stalls as insufficient
        # evidence (issue #451) instead of re-planning on the stale
        # controller checkout.
        assert failure.value.reason == 'builder_no_pr'
        assert 'Audit evidence unavailable' in str(failure.value)
        verify.assert_called_once()
    else:
        # The builder failed to deliver a PR; the router re-plans
        # and the planner's question escalation stalls the run. The
        # delivery error is in the re-plan evidence.
        assert failure.value.reason == 'planner_question'
        assert any('no open task PR' in (m.text or '') for m in roles['planner'].calls[1])
        verify.assert_called_once()
    open_pr.assert_not_called()
    roles['reviewer'].run.assert_not_called()
    roles['merger'].run.assert_not_called()

    head = git('rev-parse', 'HEAD')
    assert review.preservation['branch'] == branch
    assert review.preservation['head_sha'] == head
    if mode == 'unchanged':
        assert '' in seen
        assert review.preservation['outcome'] == 'unchanged'
    elif mode == 'rejected':
        assert other in seen
        assert review.preservation['outcome'] == 'failed'
        assert 'push' in review.preservation['detail']
    elif repair:
        assert git('rev-parse', 'refs/remotes/origin/main') == initial
        if mode != 'repair-inherited-workflow':
            assert git('rev-parse', 'HEAD^1') in seen
            assert review.preservation['outcome'] == 'failed'
            detail = 'protected' if mode == 'repair-restored-workflow' else 'origin fetch URL'
            assert detail in review.preservation['detail']
    elif mode in ('protected-history', 'ignored-history', 'wrong-origin'):
        assert '' in seen
        assert review.preservation['outcome'] == 'failed'
        assert ('URL' if mode == 'wrong-origin' else 'protected') in review.preservation['detail']
    else:
        assert head in seen and head != initial
        assert review.preservation['outcome'] == 'pushed'
        assert git('show', f'{head}:example.txt') == 'committed'
        assert git('show', f'{head}:notes.txt') == 'uncommitted'
        assert set(git('ls-tree', '-r', '--name-only', head).splitlines()) == {
            '.gitignore', 'example.txt', 'notes.txt',
        }

def test_worker_bootstrap_uses_fresh_checkout(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    (tmp_path / 'crew-ledger.jsonl').touch()
    for name in ('HOME', 'GH_CONFIG_DIR', 'GH_HOST', 'GH_PROMPT_DISABLED',
                 'GIT_TERMINAL_PROMPT', 'GIT_CONFIG_NOSYSTEM'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(tools, '_run', Mock(return_value=''))
    bootstrap = dict(repo=tools.ALLOWED_REPO, branch='crew/task-7', commit='a' * 40,
                     token='ghs_' + 'a' * 100)
    checkouts = []
    for attempt in ('first', 'second'):
        root = tmp_path / attempt
        root.mkdir()
        sandbox_worker.checkout(root, bootstrap)
        checkouts.append(Path.cwd())
        assert not Path('crew-ledger.jsonl').exists()
        assert not Path('scratch').exists()
        Path('scratch').touch()
        assert (Path(os.environ['GH_CONFIG_DIR']) / 'hosts.yml').stat().st_mode & 0o777 == 0o600
    assert set(checkouts) == {tmp_path / 'first/checkout', tmp_path / 'second/checkout'}


def _checkout_with_token(monkeypatch, tmp_path, token):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(tools, '_run', Mock(return_value=''))
    root = tmp_path / 'root'
    root.mkdir()
    bootstrap = dict(repo=tools.ALLOWED_REPO, branch='crew/task-7', commit='a' * 40,
                     token=token)
    return sandbox_worker.checkout(root, bootstrap), root


def test_worker_checkout_accepts_ghs_token_with_dash_and_dot(monkeypatch, tmp_path):
    # GitHub installation tokens are 390 chars, start with ghs_, and contain
    # '-' and '.' — the old [A-Za-z0-9_]+ check rejected every real token,
    # which is why the re-run canary's worker died in checkout().
    token = 'ghs_' + 'a' * 200 + '-' + 'b' * 100 + '.' + 'c' * 84
    assert len(token) == 390
    (branch, returned), root = _checkout_with_token(monkeypatch, tmp_path, token)
    assert (branch, returned) == ('crew/task-7', token)
    assert (root / 'home' / 'gh' / 'hosts.yml').read_text().count(token) == 1


def test_worker_checkout_rejects_non_ghs_token(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match='invalid installation token'):
        _checkout_with_token(monkeypatch, tmp_path, 'abc123')


def test_drop_token_env_vars_removes_them_from_the_worker_process(monkeypatch):
    # The fifth canary found GITHUB_TOKEN, GH_TOKEN and
    # REVIEWER_GITHUB_TOKEN present in the builder's shell from an
    # unidentified source outside the crew code. clean_env hides them
    # from the shell, but that alone would leave them in the worker
    # process where other tools' child envs could carry them — so the
    # worker drops them from its own environment outright.
    for var in sandbox_worker._TOKEN_ENV_VARS:
        monkeypatch.setenv(var, "ghs_" + "x" * 100)
    # An unrelated var must survive the drop.
    monkeypatch.setenv("GH_CONFIG_DIR", "/tmp/fake-gh")
    sandbox_worker._drop_token_env_vars()
    for var in sandbox_worker._TOKEN_ENV_VARS:
        assert var not in os.environ
    assert os.environ["GH_CONFIG_DIR"] == "/tmp/fake-gh"


def _mock_github_token_mint(monkeypatch, token):
    monkeypatch.setenv('CREW_GITHUB_APP_PRIVATE_KEY', 'fake signing key')
    monkeypatch.setattr(sandbox.jwt, 'encode', Mock(return_value='fake.jwt'))
    response = Mock()
    response.json.return_value = {'token': token}
    client = MagicMock()
    client.__enter__.return_value = client
    client.post.return_value = response
    monkeypatch.setattr(sandbox.httpx, 'Client', Mock(return_value=client))


def test_github_token_accepts_ghs_token_with_dash_and_dot(monkeypatch):
    # GitHub installation tokens are 390 chars, start with ghs_, and contain
    # '-' and '.' — the old [A-Za-z0-9_]+ check rejected every real token.
    token = 'ghs_' + 'a' * 200 + '-' + 'b' * 100 + '.' + 'c' * 84
    assert len(token) == 390
    _mock_github_token_mint(monkeypatch, token)
    config = CrewConfig(deadline_iso='2099-01-01T00:00:00Z',
                        github_app_id='6052362', github_app_installation_id='188869358')
    assert sandbox.github_token(config) == token


def test_github_token_rejects_non_ghs_token(monkeypatch):
    _mock_github_token_mint(monkeypatch, 'abc123')
    config = CrewConfig(deadline_iso='2099-01-01T00:00:00Z',
                        github_app_id='6052362', github_app_installation_id='188869358')
    with pytest.raises(ValueError, match='invalid GitHub installation token'):
        sandbox.github_token(config)
