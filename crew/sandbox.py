"""Trusted controller for a single disposable builder execution."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shlex
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import jwt
from agent_framework import tool
from azure.core.exceptions import ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient, BlobSasPermissions, generate_blob_sas

from . import jobs, tools
from .spend import TaskLimitExceeded, remaining_task_seconds, task_limits

MAX_MESSAGE = 512 * 1024
JOB_SECONDS = 3600
_ACTIVE = ContextVar('builder_sandbox', default=None)
_LOG = logging.getLogger(__name__)


class SandboxUnavailable(RuntimeError):
    pass


def encode(value):
    data = json.dumps(value).encode()
    if len(data) > MAX_MESSAGE:
        raise ValueError('sandbox message exceeds size limit')
    return data


def read_message(response):
    response.raise_for_status()
    data = bytearray()
    for chunk in response.iter_bytes(chunk_size=8192):
        data.extend(chunk)
        if len(data) > MAX_MESSAGE:
            raise ValueError('sandbox message exceeds size limit')
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError('expected sandbox JSON object')
    return value


def github_token(config):
    now = int(time.time())
    app_jwt = jwt.encode({'iss': config.github_app_id, 'iat': now - 60, 'exp': now + 540},
                         os.environ['CREW_GITHUB_APP_PRIVATE_KEY'], algorithm='RS256')
    with httpx.Client(timeout=10) as client:
        response = client.post(
            f'https://api.github.com/app/installations/{config.github_app_installation_id}/access_tokens',
            headers={'Authorization': f'Bearer {app_jwt}'},
            json={'repositories': [config.repo.split('/')[1]],
                  'permissions': {'contents': 'write', 'pull_requests': 'write'}},
        )
        response.raise_for_status()
        token = response.json()['token']
        # GitHub installation tokens start with ghs_ and contain '-' and '.';
        # do not pin the full character set — GitHub controls the format.
        if not isinstance(token, str) or not token.startswith('ghs_'):
            raise ValueError('invalid GitHub installation token')
        return token


class Sandbox:
    def __init__(self, job, request, response):
        self.job = job
        self.request = request
        self.response = response
        self.head = None
        self.execution = None
        self.failed = False
        self.lock = asyncio.Lock()

    def check(self):
        if self.failed:
            raise SandboxUnavailable('builder sandbox transport failed')

    async def receive(self, message_id, timeout):
        deadline = time.monotonic() + timeout
        next_status = time.monotonic() + 10
        while time.monotonic() < deadline:
            remaining_task_seconds()
            try:
                data = self.response.download_blob(offset=0, length=MAX_MESSAGE + 1).readall()
            except ResourceNotFoundError:
                pass
            else:
                if len(data) > MAX_MESSAGE:
                    raise ValueError('sandbox response too large')
                reply = json.loads(data)
                if not isinstance(reply, dict) or not isinstance(reply.get('id'), str):
                    raise ValueError('invalid sandbox response')
                if reply['id'] == message_id:
                    return reply
            if time.monotonic() >= next_status:
                if jobs.execution_status(self.job, self.execution) in {'Failed', 'Succeeded', 'Stopped', 'Degraded'}:
                    raise SandboxUnavailable('builder execution exited before responding')
                next_status = time.monotonic() + 10
            await asyncio.sleep(1)
        raise SandboxUnavailable('builder sandbox did not respond')

    async def preserve(self, branch):
        # Best-effort cleanup after even a task timeout. Allow the worker a
        # short window to finish its checkpoint before revoking its token.
        result = dict(branch=branch, head_sha=None, outcome='failed',
                      detail='no sandbox confirmation of preservation push')
        try:
            with task_limits(float('inf'), 0.75):
                async with asyncio.timeout(remaining_task_seconds()):
                    reply = await self.call('preserve', {}, timeout=40)
            data = json.loads(reply['text'])
            head, outcome, detail = (data[k] for k in ('head_sha', 'outcome', 'detail'))
            if (reply['ok'] and isinstance(detail, str) and detail.isprintable()
                    and outcome in ('pushed', 'unchanged', 'failed')
                    and (tools._valid_sha(head) or (head is None and outcome == 'failed'))):
                result.update(head_sha=head, outcome=outcome, detail=detail)
        except Exception:
            # Transport errors can contain signed URLs; keep the generic result.
            pass
        return result

    async def call(self, name, kwargs, *, timeout=320):
        async with self.lock:
            if name != 'preserve':
                self.check()
            msg_id = uuid4().hex
            data = encode(dict(id=msg_id, operation=name, arguments=kwargs))
            try:
                self.request.upload_blob(data, overwrite=True)
                reply = await self.receive(msg_id, timeout)
                if type(reply.get('ok')) is not bool or not isinstance(reply.get('text'), str):
                    raise ValueError('invalid tool response')
            except (TaskLimitExceeded, asyncio.CancelledError):
                raise
            except Exception:
                if name != 'preserve':
                    self.failed = True  # The SDK may catch tool exceptions.
                raise SandboxUnavailable('builder sandbox transport failed') from None
            return reply


@asynccontextmanager
async def open_sandbox(config, branch, *, grants=None):
    """Start the builder sandbox, with the planner's per-task grants.

    `grants` is the tuple of allowlist regexes validate_grants
    approved for this task; the worker builds its shell policy with
    them. Mid-run grant additions go through the worker's set_grants
    operation instead (the sandbox stays open).
    """
    token = None
    worker = None
    blobs = []
    # Transport exceptions can contain SAS URLs and ARM override data.
    try:
        try:
            tools.assert_repo_allowed(config.repo)
            if (not tools._BRANCH_RE.fullmatch(branch)
                    or not re.fullmatch(r'[a-z][a-z0-9-]*', config.sandbox_job_name)
                    or config.sandbox_job_name == config.job_name
                    or not re.fullmatch(r'[1-9][0-9]*', config.github_app_id)
                    or not re.fullmatch(r'[1-9][0-9]*', config.github_app_installation_id)
                    or not os.environ.get('CREW_GITHUB_APP_PRIVATE_KEY', '').strip()
                    or not config.azure_subscription_id.strip()
                    or not config.azure_resource_group.strip()):
                raise SandboxUnavailable('missing or invalid sandbox settings')
            url = urlsplit(config.sandbox_mailbox_url)
            if url.scheme != 'https' or not url.hostname or url.query or url.fragment or url.netloc != url.hostname:
                raise ValueError('invalid mailbox URL')
            container = url.path.strip('/')
            image_sha = Path('/opt/crew/image-sha').read_text().strip()
            commit = tools._run(['git', 'rev-parse', 'HEAD'])
            if not all(map(tools._valid_sha, (image_sha, commit))):
                raise ValueError('invalid starting commit or image SHA')
            now = datetime.now(timezone.utc)
            expiry = now + timedelta(seconds=JOB_SECONDS)
            service = BlobServiceClient(f'https://{url.hostname}', DefaultAzureCredential(), retry_total=0,
                                        connection_timeout=5, read_timeout=5)
            key = service.get_user_delegation_key(now - timedelta(minutes=5), expiry)
            prefix = uuid4().hex
            urls = []
            for name, permission in [('request', BlobSasPermissions(read=True)),
                                     ('response', BlobSasPermissions(create=True, write=True))]:
                blob = service.get_blob_client(container, f'{prefix}/{name}')
                blobs.append(blob)
                sas = generate_blob_sas(service.account_name, container, blob.blob_name,
                                        user_delegation_key=key, permission=permission,
                                        expiry=expiry, protocol='https')
                urls.append(f'{blob.url}?{sas}')
            token = github_token(config)
            blobs[0].upload_blob(encode(dict(id='bootstrap', repo=config.repo, branch=branch,
                                             commit=commit, token=token,
                                             grants=list(grants or []))), overwrite=False)
            job = replace(config, job_name=config.sandbox_job_name)
            worker = Sandbox(job, *blobs)
            worker.execution = jobs.start_job(job, template={'containers': [{
                'name': 'sandbox', 'image': tools.image_for_commit(image_sha),
                'command': ['python', '-I', '-c'],
                'args': ["import sys, runpy; sys.path.insert(0, '/opt/crew/runtime'); "
                         "runpy.run_module('crew.sandbox_worker', run_name='__main__')"],
                'env': [{'name': name, 'value': value} for name, value in
                        zip(('CREW_SANDBOX_REQUEST', 'CREW_SANDBOX_RESPONSE'), urls)],
                'resources': {'cpu': 0.5, 'memory': '1Gi'},
            }]})
            if (await worker.receive('bootstrap', 120)).get('ok') is not True:
                raise SandboxUnavailable('worker bootstrap failed')
        except (TaskLimitExceeded, asyncio.CancelledError, SandboxUnavailable):
            raise
        except Exception:
            raise SandboxUnavailable('could not start or initialize the builder sandbox') from None
        marker = _ACTIVE.set(worker)
        try:
            yield worker
        finally:
            _ACTIVE.reset(marker)
    finally:
        if token:
            try:
                httpx.delete('https://api.github.com/installation/token', timeout=5,
                             headers={'Authorization': f'Bearer {token}'}).raise_for_status()
            except Exception:
                _LOG.warning('could not revoke builder token; wait for expiry')
        if worker and worker.execution:
            try:
                jobs.stop_execution(worker.job, worker.execution)
            except Exception:
                _LOG.warning('could not stop builder execution; wait for Job timeout')
        for blob in blobs:
            try:
                blob.delete_blob()
            except Exception:
                _LOG.warning('could not delete builder mailbox object')


def remote_tools():
    def proxy(local):
        @wraps(local)
        async def remote(**kwargs):
            worker = _ACTIVE.get()
            if worker is None:
                raise SandboxUnavailable('no active builder sandbox')
            reply = await worker.call(local.__name__, kwargs)
            if local is tools.run_pytest and (failures := tools._pytest_failures.get()) is not None:
                args = shlex.split(kwargs.get('extra_args', ''))
                nodes = reply.get('failures', [])
                if isinstance(nodes, list) and all(isinstance(node, str) for node in nodes):
                    if args in ([], ['-q']) and (reply['ok'] or nodes):
                        failures.clear()
                    failures.update(nodes)
            if not reply['ok']:
                raise RuntimeError(reply['text'])
            return reply['text']
        return tool(remote)

    def run_shell(command: str) -> str:
        """Run one allowlisted shell command in the builder checkout."""
        raise AssertionError('shell is remote only')

    return [*(proxy(func) for func in tools.BUILD_FUNCTIONS), proxy(run_shell)]
