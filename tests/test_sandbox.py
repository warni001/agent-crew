"""Builder tools must fail closed outside an active sandbox."""
import asyncio
import inspect
import os
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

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


@pytest.mark.parametrize('mode', ['repair', 'broken', 'no-edit'])
def test_sandbox_lifecycle_through_shipping(monkeypatch, tmp_path, mode):
    from crew.ledger import Ledger
    from test_ship import snapshot

    branch, old, new = 'crew/task-7', 'a' * 40, 'b' * 40
    ledger = Ledger(tmp_path / 'ledger.jsonl')
    config = CrewConfig(ledger_path=str(ledger.path), deadline_iso='2099-01-01T00:00:00Z')
    events = []
    worker = sandbox.Sandbox(None, Mock(), Mock())
    worker.receive = AsyncMock(side_effect=[dict(ok=True, text=old), dict(ok=True, text=new)])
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
        assert cmd[:4] == ['gh', 'api', '--hostname', 'github.com']
        assert cmd[4].endswith(f'compare/main...{worker.head}')
        return '1'

    monkeypatch.setattr(flow, '_plan_read_problem', Mock(return_value=None))
    monkeypatch.setattr(tools, '_pr_view', view)
    monkeypatch.setattr(tools, '_run', gh)
    monkeypatch.setattr(tools, 'list_open_prs', Mock(return_value='[{"number":42}]'))
    monkeypatch.setattr(tools, '_ship_findings', Mock(side_effect=[['CI failure'], []] if mode == 'repair' else [[]]))
    monkeypatch.setattr(tools, 'merge_pr', arm := Mock(return_value='PR_node'))
    monkeypatch.setattr(flow, '_watch_auto_merge', AsyncMock(return_value=[]))
    builder = Builder([_text_response(''), _tool_response('pushed'), _tool_response('repaired')])
    roles = Roles(planner=FakeAgent([_text_response('plan')]), builder=builder,
                  reviewer=Mock(run=approve), merger=Mock())
    review = flow.ReviewAttempt(branch)
    task = 'Merge PR #42' if mode == 'no-edit' else 'Make a change'
    if mode == 'broken':
        with pytest.raises(flow.TaskStalled) as stalled:
            asyncio.run(flow.run_task(roles, task, config, review=review))
        assert stalled.value.reason == 'sandbox_unavailable'
        assert events == ['start', 'stop']
        assert len(builder.calls) == 1
        arm.assert_not_called()
    else:
        outputs = asyncio.run(flow.run_task(roles, task, config, review=review))
        assert 'GitHub confirmed' in str(outputs[-1])
        if mode == 'repair':
            assert events == ['start', old, new, 'stop']
            assert len(builder.calls) == 3 and len(set(map(id, builder.sessions))) == 1
            arm.assert_called_once_with(config.repo, 42, new)
        else:
            assert events == [old] and not builder.calls
            arm.assert_called_once_with(config.repo, 42, old)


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
    assert checkouts == [tmp_path / 'first/checkout', tmp_path / 'second/checkout']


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
