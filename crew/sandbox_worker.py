"""Run only inside the disposable, identity-free builder Job."""
from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import tempfile
from pathlib import Path

import httpx

from . import tools
from .sandbox import encode, read_message


# Token env vars that must never be visible inside the builder Job.
# The installation token reaches git/gh through the hosts.yml config
# file, never through env vars. The fifth canary showed GITHUB_TOKEN,
# GH_TOKEN and REVIEWER_GITHUB_TOKEN present in the builder's shell
# (carrying the installation token) even though no crew code sets them
# and the worker container starts with only the two mailbox URLs — the
# source is outside the crew code and still unidentified. So the worker
# removes them from its own environment outright (not just from the
# shell): if they are set again later by whatever put them there, the
# shell's clean_env is the second layer. The builder's tools do not
# need them — gh falls back to hosts.yml, and the reviewer token is
# never used by builder tools (record_sign_off is a reviewer tool).
_TOKEN_ENV_VARS = (
    "GITHUB_TOKEN", "GH_TOKEN", "REVIEWER_GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN",
    "GH_DEBUG", "DEBUG",
)


def _drop_token_env_vars() -> None:
    for key in _TOKEN_ENV_VARS:
        os.environ.pop(key, None)


def checkout(root, bootstrap):
    repo, branch, commit, token = (bootstrap[k] for k in ('repo', 'branch', 'commit', 'token'))
    tools.assert_repo_allowed(repo)
    if not tools._BRANCH_RE.fullmatch(branch) or not tools._valid_sha(commit):
        raise ValueError('invalid branch or starting commit')
    # GitHub installation tokens start with ghs_ and contain '-' and '.';
    # do not pin the full character set — GitHub controls the format.
    if not isinstance(token, str) or not token.startswith('ghs_'):
        raise ValueError('invalid installation token')
    home = root / 'home'
    home.mkdir(mode=0o700)
    gh = home / 'gh'
    gh.mkdir(mode=0o700)
    host = gh / 'hosts.yml'
    host.touch(mode=0o600)
    host.write_text(f'github.com:\n    user: x-access-token\n    oauth_token: {token}\n    git_protocol: https\n')
    os.environ.update(HOME=str(home), GH_CONFIG_DIR=str(gh), GH_HOST='github.com',
                      GH_PROMPT_DISABLED='1', GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1')
    work = root / 'checkout'
    work.mkdir()
    os.chdir(work)
    tools._run(['git', 'init', '-b', branch])
    tools._run(['git', 'remote', 'add', 'origin', f'https://github.com/{repo}.git'])
    tools._run(['git', 'config', 'user.name', 'foundry-agent-crew'])
    tools._run(['git', 'config', 'user.email', '363192561+foundry-agent-crew@users.noreply.github.com'])
    tools._run(['gh', 'auth', 'setup-git', '--hostname', 'github.com'])
    tools._run(['git', 'fetch', 'origin', '+refs/heads/main:refs/remotes/origin/main', commit])
    tools._run(['git', 'checkout', '-B', branch, commit])
    # A plain git push goes only to the task branch when no upstream exists.
    tools._run(['git', 'config', 'push.autoSetupRemote', 'true'])
    return branch, token


async def execute(request, operations, branch):
    failures = set()
    marker = tools._pytest_failures.set(failures)
    try:
        name, args = request['operation'], request['arguments']
        if name == 'status' and args == {}:
            if tools._run(['git', 'branch', '--show-current']) != branch:
                raise RuntimeError('worker is not on the task branch')
            tools._require_clean_checkout(branch)
            text = tools._run(['git', 'rev-parse', 'HEAD'])
        else:
            if name == 'open_pr' and (args.get('head') != branch or args.get('base', 'main') != 'main'
                                      or args.get('draft', True) is not True):
                raise ValueError('open_pr requires a draft from the task branch to main')
            if name in {'create_file', 'edit_file', 'insert_file'}:
                path = Path(args['path'])
                resolved = tools._inside_repo(args['path']).relative_to(tools._repo_root())
                if path.is_absolute() or '..' in path.parts or any(
                    p.is_relative_to('.github/workflows') or '.git' in p.parts for p in (path, resolved)
                ):
                    raise ValueError('refusing protected edit path')
            text = operations[name](**args)
            if inspect.isawaitable(text):
                text = await text
        return dict(ok=True, text=text, failures=sorted(failures))
    except Exception as exc:
        return dict(ok=False, text=str(exc), failures=sorted(failures))
    finally:
        tools._pytest_failures.reset(marker)


async def serve(request_url, response_url):
    with httpx.Client(timeout=10, trust_env=False, headers={'x-ms-version': '2023-11-03'}) as client:
        def get():
            with client.stream('GET', request_url) as response:
                return read_message(response)

        def put(message):
            client.put(response_url, content=encode(message),
                       headers={'x-ms-blob-type': 'BlockBlob'}).raise_for_status()

        bootstrap = get()
        if bootstrap.get('id') != 'bootstrap':
            raise ValueError('missing bootstrap')
        with tempfile.TemporaryDirectory(prefix='crew-builder-') as directory:
            branch, token = checkout(Path(directory), bootstrap)
            redactions = (token, request_url, response_url)
            # Remove any token env vars from the worker process itself.
            # The fifth canary found them present in the builder's shell
            # from an unidentified source outside the crew code; hiding
            # them from the shell alone (clean_env, below) would leave
            # them in the worker process where other tools' child envs
            # (via _child_env) could still carry them. Drop them here
            # so they are gone from the process, and keep clean_env as
            # the second layer in case something re-sets them later.
            _drop_token_env_vars()
            operations = {func.__name__: func for func in tools.BUILD_FUNCTIONS}
            # Clean env: the builder's shell sees only the vars it needs
            # (PATH, HOME, GH_CONFIG_DIR, GH_HOST and the git/gh prompt
            # flags). The installation token reaches git/gh through the
            # hosts.yml config file, never through env vars. Inheriting
            # os.environ let GITHUB_TOKEN, GH_TOKEN and
            # REVIEWER_GITHUB_TOKEN (carrying the installation token)
            # leak into the builder's shell from a source outside the
            # crew code — no crew code sets them, and the worker
            # container starts with only the two mailbox URLs. The
            # canary gate requires all three to read absent; clean_env
            # removes the inheritance path entirely.
            _SANDBOX_SHELL_ENV = (
                "PATH", "HOME", "GH_CONFIG_DIR", "GH_HOST",
                "GH_PROMPT_DISABLED", "GIT_TERMINAL_PROMPT",
                "GIT_CONFIG_NOSYSTEM",
            )
            shell_env = {
                key: os.environ[key]
                for key in _SANDBOX_SHELL_ENV
                if key in os.environ
            }
            operations['run_shell'] = tools.build_builder_shell(
                clean_env=True, env=shell_env,
            ).as_function().func
            last = 'bootstrap'
            put(dict(id=last, ok=True))
            while True:
                request = get()
                request_id = request.get('id')
                if request_id == last:
                    await asyncio.sleep(1)
                    continue
                if not isinstance(request_id, str) or not re.fullmatch(r'[0-9a-f]{32}', request_id):
                    raise ValueError('invalid request id')
                result = await execute(request, operations, branch)
                for secret in redactions:
                    result['text'] = result['text'].replace(secret, '<redacted>')
                    result['failures'] = [node.replace(secret, '<redacted>') for node in result['failures']]
                try:
                    encode(dict(result, id=request_id))
                except ValueError:
                    result = dict(ok=False, text='worker result exceeds size limit', failures=[])
                put(dict(result, id=request_id))
                last = request_id


if __name__ == '__main__':
    # Exceptions and CLI diagnostics may carry credentials or signed URLs.
    logging.disable(logging.CRITICAL)
    try:
        request = os.environ['CREW_SANDBOX_REQUEST']
        response = os.environ['CREW_SANDBOX_RESPONSE']
        os.environ.clear()
        os.environ['PATH'] = '/usr/local/bin:/usr/bin:/bin'
        if os.geteuid() == 0:
            raise RuntimeError('builder must run as non-root')
        asyncio.run(serve(request, response))
    except Exception:
        raise SystemExit('builder sandbox worker stopped') from None
