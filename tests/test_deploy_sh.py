"""Behavioral tests for infra/deploy.sh secret handling (#455).

The script is staged into a fake repo with stub `az` / `gh` / `git` /
`openssl` executables on PATH, so every run is offline and asserts on
what the script actually did (the stub invocation log) instead of on
its text. The staged copy is made from the real script at test time,
so the tests always exercise the current deploy.sh.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

FAKE_HEAD_SHA = "abcdef0123456789abcdef0123456789abcdef01"

AZ_STUB = r"""#!/usr/bin/env bash
echo "az $*" >> "$STUB_LOG"
case "$*" in
  *"deployment group create"*)
    echo '{"keyVaultName": {"value": "kv-test"}}'
    exit 0 ;;
  *"deployment operation group list"*) exit 0 ;;
  *"account show"*)
    echo "test-sub	00000000-0000-0000-0000-000000000000"
    exit 0 ;;
  *"bicep version"*) exit 0 ;;
  *"group create"*) exit 0 ;;
  *"ad sp credential reset"*) echo "new-password-123"; exit 0 ;;
  *"ad sp create-for-rbac"*)
    echo '{"clientId":"app-id-123","clientSecret":"new-secret","subscriptionId":"sub-id","tenantId":"tenant-id"}'
    exit 0 ;;
  *"ad sp list"*)
    if [ "${STUB_SP_EXISTS:-0}" = "1" ]; then echo "app-id-123"; fi
    exit 0 ;;
  *"ad sp show"*) echo "oid-123"; exit 0 ;;
  *"role assignment list"*) echo "ra-id"; exit 0 ;;
  *"role assignment create"*) exit 0 ;;
  *"ad signed-in-user show"*) echo "deployer-oid"; exit 0 ;;
  *"cognitiveservices usage list"*) exit 0 ;;
  *"cognitiveservices account list"*) echo "foundry-gpt-test"; exit 0 ;;
  *"cognitiveservices account deployment list"*) echo "[]"; exit 0 ;;
  *"keyvault list"*) echo "kv-test"; exit 0 ;;
  *"keyvault secret show"*)
    case "${STUB_VAULT_SECRET:-exists}" in
      exists) echo "vault-secret-value"; exit 0 ;;
      absent) echo "ERROR: (SecretNotFound) The secret was not found." >&2; exit 1 ;;
      readfail) echo "ERROR: (Forbidden) The user does not have permission." >&2; exit 1 ;;
    esac ;;
  *"keyvault secret set"*) exit 0 ;;
  *"containerapp show"*) exit 0 ;;
  *) exit 0 ;;
esac
"""

GH_STUB = r"""#!/usr/bin/env bash
echo "gh $*" >> "$STUB_LOG"
case "$*" in
  *"auth status"*)
    if [ "${STUB_GH_AUTH:-1}" = "1" ]; then exit 0; else exit 1; fi ;;
  *"repo view"*)
    if [ "${STUB_REPO_VIEW:-1}" = "1" ]; then exit 0; else exit 1; fi ;;
  *"secret set"*) cat >/dev/null; exit 0 ;;
  *"packages/container"*) echo "${STUB_IMAGE_COUNT:-1}"; exit 0 ;;
  *"api user"*) echo "warni001"; exit 0 ;;
  *"api repos/"*"hooks"*)
    case "$*" in
      *"--method POST"*|*"--method PATCH"*) echo "{}"; exit 0 ;;
      *) echo "[]"; exit 0 ;;
    esac ;;
  *) echo "{}"; exit 0 ;;
esac
"""

GIT_STUB = r"""#!/usr/bin/env bash
echo "git $*" >> "$STUB_LOG"
case "$*" in
  *"pull --rebase"*) exit 0 ;;
  *"remote.origin.url"*) echo "$STUB_ORIGIN_URL"; exit 0 ;;
  *"rev-parse HEAD"*) echo "abcdef0123456789abcdef0123456789abcdef01"; exit 0 ;;
  *"branch --show-current"*) echo "main"; exit 0 ;;
  *) exit 0 ;;
esac
"""

OPENSSL_STUB = r"""#!/usr/bin/env bash
echo "openssl $*" >> "$STUB_LOG"
echo "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
"""


def _write_stub(bind: Path, name: str, text: str) -> None:
    path = bind / name
    path.write_text(text)
    path.chmod(0o755)


@pytest.fixture
def staged(tmp_path, repo_root):
    """Fake repo: the real deploy.sh + bicep files, stub CLIs on PATH."""
    repo = tmp_path / "repo"
    infra = repo / "infra"
    infra.mkdir(parents=True)
    for name in ("deploy.sh", "main.bicep", "main.bicepparam"):
        shutil.copy(repo_root / "infra" / name, infra / name)
    bind = tmp_path / "bin"
    bind.mkdir()
    _write_stub(bind, "az", AZ_STUB)
    _write_stub(bind, "gh", GH_STUB)
    _write_stub(bind, "git", GIT_STUB)
    _write_stub(bind, "openssl", OPENSSL_STUB)
    # Shadow tools dir: every real binary the script needs except gh,
    # for the "gh binary missing" run (PATH without /usr/bin).
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("bash", "python3", "printenv", "grep", "dirname", "pwd", "cat", "sleep"):
        (tools / name).symlink_to(f"/usr/bin/{name}")
    home = tmp_path / "home"
    home.mkdir()
    log = tmp_path / "stub.log"
    log.write_text("")
    return {"repo": repo, "bin": bind, "tools": tools, "home": home, "log": log}


def _run(staged, args=(), extra_env=None, dotenv=None, no_gh=False):
    if dotenv is not None:
        (staged["repo"] / ".env").write_text(dotenv)
    if no_gh:
        # A PATH with no gh at all: the bin dir still holds the gh stub,
        # so build a gh-free copy (symlinks to the other stubs).
        no_gh_bin = staged["repo"].parent / "bin_no_gh"
        if not no_gh_bin.exists():
            no_gh_bin.mkdir()
            for name in ("az", "git", "openssl"):
                (no_gh_bin / name).symlink_to(staged["bin"] / name)
        path = f"{no_gh_bin}:{staged['tools']}"
    else:
        path = f"{staged['bin']}:/usr/bin:/bin"
    env = {
        "PATH": path,
        "HOME": str(staged["home"]),
        "STUB_LOG": str(staged["log"]),
        "STUB_SP_EXISTS": "0",
        "STUB_GH_AUTH": "1",
        "STUB_VAULT_SECRET": "exists",
        "STUB_ORIGIN_URL": "https://github.com/warni001/agent-crew.git",
        "STUB_IMAGE_COUNT": "1",
        "STUB_REPO_VIEW": "1",
    }
    env.update(extra_env or {})
    result = subprocess.run(
        ["/usr/bin/bash", str(staged["repo"] / "infra" / "deploy.sh"), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    calls = staged["log"].read_text()
    return result, calls


def test_script_never_sources_dotenv_or_appends_credentials(repo_root):
    """Static pin: the two removed behaviors must not come back."""
    text = (repo_root / "infra" / "deploy.sh").read_text()
    assert "source ../.env" not in text
    assert "source .env" not in text
    assert "credential reset --append" not in text
    assert "credential JSON for manual copy" not in text


def test_script_syntax(repo_root):
    assert (
        subprocess.run(
            ["/usr/bin/bash", "-n", str(repo_root / "infra" / "deploy.sh")],
            capture_output=True,
            text=True,
        ).returncode
        == 0
    )


def test_no_secrets_sourced_from_dotenv(staged):
    """A poisoned repo-root .env must change nothing: config is env-only."""
    dotenv = (
        "GITHUB_REPO=someone-else/evil-repo\n"
        "CREW_CONTAINER_IMAGE=ghcr.io/evil/evil:latest\n"
        "GITHUB_CREW_TOKEN=sentinel-token-from-dotenv\n"
    )
    result, calls = _run(
        staged, dotenv=dotenv, extra_env={"STUB_VAULT_SECRET": "absent"}
    )
    assert result.returncode == 0, result.stdout + result.stderr
    # The poisoned repo never took effect (else the repo check fails).
    # The poisoned image never took effect: the default sha image deploys.
    assert f"Container image: ghcr.io/warni001/agent-crew:sha-{FAKE_HEAD_SHA}" in result.stdout
    # The sentinel token was never stored: no crew/reviewer secret set ran.
    set_calls = [line for line in calls.splitlines() if "keyvault secret set" in line]
    assert not any("foundry-agent-crew-gh-pat-repo" in line for line in set_calls)
    assert not any("ReviewerGitHubToken" in line for line in set_calls)
    assert "GITHUB_CREW_TOKEN not set" in result.stdout + result.stderr


def test_no_exported_config_fails_before_any_credential_step(staged):
    """Acceptance scenario 1: no exported config, no .env sourcing, fail early."""
    dotenv = (
        "GITHUB_CREW_TOKEN=sentinel-token-from-dotenv\n"
        "REVIEWER_GITHUB_TOKEN=sentinel-reviewer-from-dotenv\n"
    )
    result, calls = _run(staged, dotenv=dotenv, extra_env={"STUB_GH_AUTH": "0"})
    assert result.returncode != 0
    assert "gh is not authenticated" in result.stdout + result.stderr
    assert "ad sp" not in calls
    assert "group create" not in calls
    assert "clientSecret" not in result.stdout


def test_gh_binary_missing_fails_before_any_credential_step(staged):
    result, calls = _run(staged, no_gh=True)
    assert result.returncode != 0
    assert "gh CLI not found" in result.stdout + result.stderr
    assert "ad sp" not in calls
    assert "group create" not in calls
    assert "clientSecret" not in result.stdout


def test_rerun_leaves_existing_credential_alone(staged):
    """Acceptance scenario 2: an existing credential survives a re-run."""
    result, calls = _run(staged, extra_env={"STUB_SP_EXISTS": "1"})
    assert result.returncode == 0, result.stdout + result.stderr
    assert "credential reset" not in calls
    assert "secret set" not in calls
    assert "leaving its credential alone" in result.stdout


def test_rotate_flag_rotates_credential(staged):
    result, calls = _run(
        staged,
        args=["--rotate-deploy-credential"],
        extra_env={"STUB_SP_EXISTS": "1"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "credential reset" in calls
    assert "--append" not in calls
    assert "secret set" in calls
    assert "rotating its credential" in result.stdout


def test_prepare_ledger_and_rotate_flags_combine(staged):
    """--prepare-ledger uses the placeholder (no image check) with rotation."""
    result, calls = _run(
        staged,
        args=["--prepare-ledger", "--rotate-deploy-credential"],
        extra_env={"STUB_SP_EXISTS": "1", "STUB_IMAGE_COUNT": "0"},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "credential reset" in calls
    assert "packages/container" not in calls


def test_unknown_flag_exits_usage(staged):
    result, _calls = _run(staged, args=["--bogus"])
    assert result.returncode == 2
    assert "Usage:" in result.stdout + result.stderr


def test_vault_read_failure_is_not_absence(staged):
    """A failed vault read must not be treated as 'secret missing'."""
    result, calls = _run(staged, extra_env={"STUB_VAULT_SECRET": "readfail"})
    assert result.returncode != 0
    assert "keyvault secret set" not in calls
    assert "deployment group create" not in calls
    assert "refusing to overwrite" in result.stdout + result.stderr


def test_repo_mismatch_fails_before_side_effects(staged):
    result, calls = _run(
        staged,
        extra_env={"STUB_ORIGIN_URL": "https://github.com/someone-else/agent-crew.git"},
    )
    assert result.returncode != 0
    assert "group create" not in calls
    assert "is not warni001/agent-crew" in result.stdout + result.stderr


def test_unpublished_image_fails_before_side_effects(staged):
    result, calls = _run(staged, extra_env={"STUB_IMAGE_COUNT": "0"})
    assert result.returncode != 0
    assert "group create" not in calls
    assert "is not published" in result.stdout + result.stderr


def test_claude_activation_advice_removed(staged):
    """The skip notice stays factual; the 'set it and re-run' advice is gone."""
    result, _calls = _run(staged)
    assert result.returncode == 0, result.stdout + result.stderr
    combined = result.stdout + result.stderr
    assert "re-run to add Claude" not in combined
    assert "set CLAUDE_ORGANIZATION_NAME" not in combined
    assert "the Claude deployment will be skipped" in combined
