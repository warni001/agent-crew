"""Run only inside the disposable, identity-free builder Job."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import tempfile
from fnmatch import fnmatchcase
from pathlib import Path

import httpx

from . import tools
from .sandbox import encode, read_message
from .spend import TaskLimitExceeded, task_limits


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


def _has_protected_task_edits(git, initial, head, main, blocked):
    for line in git('rev-list', '--parents', f'{initial}..{head}', f'^{main}').splitlines():
        commit, *parents = line.split()
        if len(parents) > 1:
            # A merge may inherit protected paths from main, but its result
            # must not change them relative to a verified upstream parent.
            upstream = [parent for parent in parents if not git('rev-list', '-1', parent, f'^{main}')]
            parents = upstream or parents
        for base in parents or ['--root']:
            paths = git('diff-tree', '--no-commit-id', '--name-only', '--no-renames', '-r', '-z',
                        base, commit).split('\0')
            if any(blocked(path) for path in paths if path):
                return True
    return False


def _preserve_work(branch, initial, origin):
    """Snapshot the failed worktree on the task branch, without using its index."""
    head = None
    detail = 'could not verify the task checkout'

    def git(*args, **kwargs):
        return tools._run(['git', '--no-replace-objects', '-c', 'core.hooksPath=/dev/null', *args],
                          raw_stdout=True, **kwargs)

    try:
        # Leave time for the worker to report the result to the controller.
        with task_limits(float('inf'), 0.5):
            if not tools._BRANCH_RE.fullmatch(branch) or git('branch', '--show-current').strip() != branch:
                raise ValueError('not on the task branch')
            head = git('rev-parse', 'HEAD').strip()
            if not tools._valid_sha(head) or not tools._valid_sha(initial):
                raise ValueError('invalid commit ID')
            if git('remote', 'get-url', '--push', '--all', 'origin').splitlines() != [origin]:
                detail = 'origin push URL did not match the sandbox bootstrap'
                raise ValueError(detail)
            git('merge-base', '--is-ancestor', initial, head)
            detail = 'could not snapshot eligible files'
            if git('ls-files', '--unmerged', '-z') or (Path('.git') / 'MERGE_HEAD').exists():
                detail = 'cannot snapshot an unfinished merge or unmerged index'
                raise ValueError(detail)
            with tempfile.TemporaryDirectory(prefix='crew-wip-') as directory:
                env = dict(os.environ, GIT_INDEX_FILE=str(Path(directory) / 'index'))
                git('read-tree', head, env=env)
                ignored = set(git('ls-files', '-ci', '--exclude-standard', '-z', env=env).split('\0'))
                ignored.update(git('ls-files', '-oi', '--exclude-standard', '-z', env=env).split('\0'))

                def blocked(path):
                    return (path in ignored or Path(path).is_relative_to('.github/workflows')
                            or path == 'crew-ledger.jsonl' or any(
                                part != '.env.example' and fnmatchcase(part, pattern) for part in Path(path).parts
                                for pattern in tools._RUNTIME_PATTERNS))

                # Refuse protected changes in local history, even if later reverted.
                committed = set(git('log', '--format=', '--name-only', '--no-renames', '-m', '-z',
                                    f'{initial}..{head}').split('\0')) - {''}
                history_ignored = set()
                if committed:
                    # shortcut: use current ignore rules; inspect per-commit rules
                    # if checkpoints must also enforce rules removed during the task.
                    matches = git('check-ignore', '--no-index', '--verbose', '-z', '--stdin',
                                  env=env, stdin='\0'.join(sorted(committed)) + '\0',
                                  success_codes=(0, 1)).split('\0')[:-1]
                    # Git emits source, line, pattern, path; ! is a negation.
                    history_ignored.update(path for pattern, path in zip(matches[2::4], matches[3::4])
                                           if not pattern.startswith('!'))

                def blocked_in_history(path):
                    return path in history_ignored or blocked(path)

                if any(blocked_in_history(path) for path in committed):
                    detail = 'could not verify upstream main for protected or ignored files'
                    if git('remote', 'get-url', '--all', 'origin').splitlines() != [origin]:
                        detail = 'origin fetch URL did not match the sandbox bootstrap'
                        raise ValueError(detail)
                    git('fetch', '--no-tags', '--refmap=', 'origin', 'refs/heads/main')
                    main = git('rev-parse', '--verify', 'FETCH_HEAD^{commit}').strip()
                    if not tools._valid_sha(main):
                        raise ValueError(detail)
                    if _has_protected_task_edits(git, initial, head, main, blocked_in_history):
                        detail = 'local commit history includes protected or ignored files'
                        raise ValueError(detail)
                paths = git('ls-files', '-co', '--exclude-standard', '-z', env=env).split('\0')
                eligible = [path for path in paths if path and not blocked(path)]
                if eligible:
                    pathspec = Path(directory) / 'paths'
                    pathspec.write_bytes(b'\0'.join(map(os.fsencode, eligible)) + b'\0')
                    git('--literal-pathspecs', 'add', '-A', f'--pathspec-from-file={pathspec}',
                        '--pathspec-file-nul', env=env)
                staged = git('diff', '--cached', '--name-only', '--no-renames', '-z', env=env)
                if any(blocked(path) for path in staged.split('\0') if path):
                    detail = 'snapshot contains protected or ignored files'
                    raise ValueError(detail)
                if staged:
                    git('commit', '--no-gpg-sign', '-m', 'WIP: preserve failed crew task', env=env)
                    head = git('rev-parse', 'HEAD').strip()
                    # The sandbox may run another build on this HEAD. Update
                    # only the snapshotted paths in its real index, not the
                    # worktree or unrelated staged entries.
                    detail = 'could not reconcile the index after making the WIP commit'
                    pathspec.write_bytes(os.fsencode(staged))
                    git('--literal-pathspecs', 'reset', '-q', head,
                        f'--pathspec-from-file={pathspec}', '--pathspec-file-nul')
            if head == initial:
                return dict(head_sha=head, outcome='unchanged', detail='no eligible changes to push')
            detail = 'push failed or was rejected; remote update not confirmed'
            git('-c', 'remote.origin.mirror=false', 'push', '--no-follow-tags',
                '--recurse-submodules=no', 'origin', f'{head}:refs/heads/{branch}')
    except (OSError, RuntimeError, ValueError, TaskLimitExceeded):
        # Git diagnostics may contain credentials or checkout-controlled text.
        return dict(head_sha=head if tools._valid_sha(head) else None, outcome='failed', detail=detail)
    return dict(head_sha=head, outcome='pushed', detail='saved to the task branch')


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
            if name == 'preserve':
                text = json.dumps(text)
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
            operations['preserve'] = lambda: _preserve_work(
                branch, bootstrap['commit'], f"https://github.com/{bootstrap['repo']}.git",
            )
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
            # Planner grants for this task, from the bootstrap: they
            # extend the shell allowlist for this task only, and were
            # validated against the denylist floor by the controller.
            # set_grants re-applies them when the planner adds a grant
            # mid-run (the sandbox stays open); it re-validates here
            # too, so a bad pattern can never widen the denylist.
            grants = bootstrap.get('grants') or []
            operations['run_shell'] = tools.build_builder_shell(
                clean_env=True, env=shell_env, grants=grants,
            ).as_function().func

            def _set_grants(patterns):
                for pattern in patterns:
                    for denied in tools._SHELL_POLICY_DENYLIST:
                        if re.search(denied, pattern):
                            raise ValueError(f"grant pattern is forbidden by the denylist ({denied})")
                operations['run_shell'] = tools.build_builder_shell(
                    clean_env=True, env=shell_env, grants=patterns,
                ).as_function().func
                return 'grants updated'
            operations['set_grants'] = _set_grants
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
