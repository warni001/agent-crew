"""Role agents: reviewer/auditor model + reasoning effort (Luna plumbing).

Contract: the reviewer takes CREW_MODEL_REVIEWER; the audit turn
takes CREW_MODEL_AUDITOR and otherwise follows the reviewer (the
auditor is rarely called). Reasoning effort rides the same roles
via the Responses API ``reasoning`` option, classic endpoint only.
"""
from __future__ import annotations

import asyncio
import json
import os
from unittest import mock

import pytest

from conftest import require_crew


@pytest.fixture
def roles_mod():
    return require_crew("roles")


@pytest.fixture
def ponytail_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    content = "# Test coding standard\nPrefer the simplest existing tool.\n"
    (tmp_path / "ponytail.md").write_text(content, encoding="utf-8")
    return content


@pytest.mark.parametrize("role", ["planner", "builder", "reviewer"])
def test_role_instructions_include_ponytail(roles_mod, ponytail_file, role):
    assert ponytail_file in roles_mod._role_instructions(role)


def test_builder_instructions_use_ponytail_fallback(roles_mod, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert roles_mod.PONYTAIL_CHECKLIST in roles_mod._role_instructions("builder")


def test_merger_instructions_do_not_include_ponytail(roles_mod, ponytail_file):
    assert ponytail_file not in roles_mod._role_instructions("merger")
    assert roles_mod.PONYTAIL_CHECKLIST not in roles_mod._role_instructions("merger")


@pytest.mark.parametrize(
    ("role", "description"),
    [
        (
            "auditor",
            "Description: Use this skill when deciding whether a builder failure calls "
            "for a change to the test, plan, or implementation.",
        ),
        (
            "diagnosis",
            "Description: Use this skill when deciding whether stall evidence identifies "
            "a defect in the crew loop.",
        ),
    ],
    ids=["auditor", "diagnosis"],
)
def test_diagnostic_skill_starts_with_description(repo_root, role, description):
    with (repo_root / "skills" / role / "SKILL.md").open(encoding="utf-8") as skill:
        assert skill.readline().startswith(description)


@pytest.mark.parametrize("role", ["auditor", "diagnosis"])
@pytest.mark.parametrize("reply_kind", ["valid", "non-JSON", "invalid fields"])
def test_diagnostic_turn_loads_skill_and_validates_reply(
    roles_mod, repo_root, tmp_path, monkeypatch, role, reply_kind
):
    monkeypatch.setattr(roles_mod, "_IMAGE_ASSETS", tmp_path / "absent-image")
    config = roles_mod.CrewConfig()
    if role == "auditor":
        reply = {
            "verdict": {"test_follows_goal": True, "behavior_concrete": True, "summary": "Test matches goal"},
            "prescription": {"change": "Fix the implementation", "owner": "builder"},
        }
        if reply_kind == "invalid fields":
            reply["prescription"]["owner"] = "unknown"
        turn = roles_mod.audit_builder_failure(
            config, task="Fix X", behavior="Expected behavior", failing_test="test_x", evidence="Failure"
        )
    else:
        monkeypatch.setattr(roles_mod, "list_repo_files", lambda: "crew/orchestration.py\n")
        reply = {
            "title": "Fix the loop",
            "evidence": "Failure",
            "enforcing_code": {"file": "crew/orchestration.py", "function": "run_task"},
            "mechanism": "The gate rejects valid input",
            "candidates": [
                {"name": "Fix gate", "tradeoff": "Changes validation"},
                {"name": "Fix parser", "tradeoff": "Changes parsing"},
            ],
            "chosen": "Fix gate",
            "rationale": "Keeps the parser unchanged",
            "files": ["crew/orchestration.py"],
        }
        if reply_kind == "invalid fields":
            reply["candidates"][1]["name"] = "fix gate"
        turn = roles_mod.diagnose_stall(config, "task_loop_detected", "Failure", task="Fix X")
    raw = "not JSON" if reply_kind == "non-JSON" else json.dumps(reply)
    agent = mock.Mock(run=mock.AsyncMock(return_value=raw))
    factory = mock.Mock(return_value=agent)
    monkeypatch.setattr(roles_mod, "Agent", factory)
    monkeypatch.setattr(roles_mod, "make_chat_client", mock.Mock())

    assert asyncio.run(turn) == (reply if reply_kind == "valid" else None)
    agent.run.assert_awaited_once()
    instructions = roles_mod._role_instructions(role)
    skill = (repo_root / "skills" / role / "SKILL.md").read_text(encoding="utf-8").rstrip()
    assert skill and instructions.startswith(skill)
    assert "Scope lock: work only in warni001/agent-crew." in instructions
    assert factory.call_args.kwargs["instructions"] == instructions


def test_reasoning_options_none_is_no_option(roles_mod):
    assert roles_mod._reasoning_options("gpt-6-2-sol", None) is None


def test_reasoning_options_max_classic(roles_mod):
    assert roles_mod._reasoning_options("gpt-6-luna", "max") == {
        "reasoning": {"effort": "max"}
    }


def test_reasoning_options_rejects_bad_effort(roles_mod):
    with pytest.raises(ValueError, match="reasoning effort"):
        roles_mod._reasoning_options("gpt-6-luna", "turbo")


def test_reasoning_options_rejects_azure_ai_effort(roles_mod):
    # The LiteLLM (Chat Completions) path takes reasoning_effort, not
    # reasoning — an unverified translation, so it fails loudly.
    with pytest.raises(ValueError, match="classic Azure endpoint"):
        roles_mod._reasoning_options("azure_ai/deepseek-v4", "max")


def test_reasoning_options_azure_ai_without_effort_is_none(roles_mod):
    assert roles_mod._reasoning_options("azure_ai/deepseek-v4", None) is None


def _luna_config(monkeypatch):
    config_mod = require_crew("config")
    monkeypatch.setenv("CREW_MODEL_REVIEWER", "gpt-6-luna")
    monkeypatch.setenv("CREW_MODEL_REVIEWER_EFFORT", "max")
    return config_mod.CrewConfig.from_env(env=dict(os.environ))


def test_reviewer_agent_carries_reasoning_options(roles_mod, clean_env, monkeypatch):
    config = _luna_config(monkeypatch)
    assert config.auditor_model == "gpt-6-luna"
    assert config.auditor_effort == "max"
    reviewer = roles_mod.build_roles(config)["reviewer"]
    assert reviewer.default_options["reasoning"] == {"effort": "max"}


def test_reviewer_agent_without_effort_has_no_reasoning_option(
    roles_mod, clean_env, monkeypatch
):
    config_mod = require_crew("config")
    config = config_mod.CrewConfig.from_env(env=dict(os.environ))
    reviewer = roles_mod.build_roles(config)["reviewer"]
    assert "reasoning" not in reviewer.default_options


def test_planner_builder_merger_carry_effort_when_set(roles_mod, clean_env, monkeypatch):
    config_mod = require_crew("config")
    monkeypatch.setenv("CREW_MODEL_PLANNER_EFFORT", "high")
    monkeypatch.setenv("CREW_MODEL_BUILDER_EFFORT", "medium")
    monkeypatch.setenv("CREW_MODEL_MERGER_EFFORT", "low")
    config = config_mod.CrewConfig.from_env(env=dict(os.environ))
    roles = roles_mod.build_roles(config)
    assert roles["planner"].default_options["reasoning"] == {"effort": "high"}
    assert roles["builder"].default_options["reasoning"] == {"effort": "medium"}
    assert roles["merger"].default_options["reasoning"] == {"effort": "low"}


def test_planner_builder_merger_without_effort_have_no_reasoning_option(
    roles_mod, clean_env, monkeypatch
):
    config_mod = require_crew("config")
    for var in (
        "CREW_MODEL_PLANNER_EFFORT",
        "CREW_MODEL_BUILDER_EFFORT",
        "CREW_MODEL_MERGER_EFFORT",
    ):
        monkeypatch.delenv(var, raising=False)
    config = config_mod.CrewConfig.from_env(env=dict(os.environ))
    roles = roles_mod.build_roles(config)
    for role in ("planner", "builder", "merger"):
        assert "reasoning" not in roles[role].default_options


def test_audit_uses_auditor_model_and_effort(roles_mod, clean_env, monkeypatch, tmp_path):
    monkeypatch.setattr(roles_mod, "_IMAGE_ASSETS", tmp_path / "absent-image")
    config = _luna_config(monkeypatch)
    verdict = {
        "verdict": {
            "test_follows_goal": True,
            "behavior_concrete": True,
            "summary": "the test asserts its own setup",
        },
        "prescription": {"change": "fix the test", "owner": "test"},
    }
    agent = mock.Mock(run=mock.AsyncMock(return_value=json.dumps(verdict)))
    factory = mock.Mock(return_value=agent)
    monkeypatch.setattr(roles_mod, "Agent", factory)
    monkeypatch.setattr(roles_mod, "make_chat_client", mock.Mock())
    result = asyncio.run(
        roles_mod.audit_builder_failure(
            config, task="T", behavior="B", failing_test="F", evidence="E"
        )
    )
    assert result == verdict
    roles_mod.make_chat_client.assert_called_once_with(
        config, "gpt-6-luna", role="failure_audit"
    )
    assert factory.call_args.kwargs["default_options"] == {
        "reasoning": {"effort": "max"}
    }


def test_audit_payload_carries_test_source_and_feature_content(roles_mod, clean_env, monkeypatch, tmp_path):
    monkeypatch.setattr(roles_mod, "_IMAGE_ASSETS", tmp_path / "absent-image")
    config = roles_mod.CrewConfig()
    verdict = {
        "verdict": {"test_follows_goal": True, "behavior_concrete": True, "summary": "ok"},
        "prescription": {"change": "fix the code", "owner": "builder"},
    }
    agent = mock.Mock(run=mock.AsyncMock(return_value=json.dumps(verdict)))
    factory = mock.Mock(return_value=agent)
    monkeypatch.setattr(roles_mod, "Agent", factory)
    monkeypatch.setattr(roles_mod, "make_chat_client", mock.Mock())
    asyncio.run(
        roles_mod.audit_builder_failure(
            config, task="T", behavior="B", failing_test="F", evidence="E",
            test_source="def test_x():\n    assert True\n",
            feature_content="Feature: X\n  Scenario: Y\n",
        )
    )
    payload = json.loads(agent.run.await_args.args[0])
    assert payload["test_source"] == "def test_x():\n    assert True\n"
    assert payload["feature_content"] == "Feature: X\n  Scenario: Y\n"


def test_audit_payload_omits_empty_evidence_fields(roles_mod, clean_env, monkeypatch, tmp_path):
    monkeypatch.setattr(roles_mod, "_IMAGE_ASSETS", tmp_path / "absent-image")
    config = roles_mod.CrewConfig()
    verdict = {
        "verdict": {"test_follows_goal": True, "behavior_concrete": True, "summary": "ok"},
        "prescription": {"change": "fix the code", "owner": "builder"},
    }
    agent = mock.Mock(run=mock.AsyncMock(return_value=json.dumps(verdict)))
    factory = mock.Mock(return_value=agent)
    monkeypatch.setattr(roles_mod, "Agent", factory)
    monkeypatch.setattr(roles_mod, "make_chat_client", mock.Mock())
    asyncio.run(
        roles_mod.audit_builder_failure(
            config, task="T", behavior="B", failing_test="F", evidence="E"
        )
    )
    payload = json.loads(agent.run.await_args.args[0])
    assert payload == {"task": "T", "behavior": "B", "failing_test": "F", "evidence": "E"}


def test_auditor_skill_has_dual_hypothesis_feature_and_null_rules(repo_root):
    skill = (repo_root / "skills" / "auditor" / "SKILL.md").read_text(encoding="utf-8")
    assert "argue both sides" in skill
    assert "the implementation is at fault" in skill
    assert "the test suite or Gherkin spec is at fault" in skill
    assert "feature_content" in skill
    assert "name\nthat scenario in `prescription.change`" in skill or "name that scenario in `prescription.change`" in skill
    assert "return `null` rather than guessing" in skill
