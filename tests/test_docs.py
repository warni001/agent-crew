"""Docs contract: the three documents carry the GHCR flow and Ponytail.

These tests run standalone — no ``crew/`` code needed — and must pass
now. They pin the two rules the repo owner set:

1. GHCR flow: crew writes code and opens PRs; CI merges; Actions
   builds and pushes the sha-tagged image only — never
   ``ghcr.io/warni001/agent-crew:latest`` — with ``GITHUB_TOKEN``
   (``packages: write``); the deploy job in ``crew-image.yml`` then
   updates the Container App to the sha-tagged image automatically
   once CI passes on the commit, with a unique revision suffix — never
   ``:latest`` (an unchanged string mints no new revision, and a
   ``:latest`` pull can resolve stale). The crew PAT stays Actions
   read-only and the crew must never attempt a direct GHCR push with
   it. The package must be made public after the first push so the
   Container App can pull anonymously.
2. Ponytail: the full rules live in ``ponytail.md``, ``AGENTS.md``
   points the crew at them, and the Reviewer checks PRs against them.

Also pinned: docs/code address the reader as "you", never in the
third person.
"""

from __future__ import annotations

import re

GHCR_IMAGE = "ghcr.io/warni001/agent-crew"
UPDATE_CMD = (
    "az containerapp update -g rg-agent-crew -n ca-agent-crew "
    "--image ghcr.io/warni001/agent-crew:sha-<commit-sha> "
    "--revision-suffix <suffix>"
)


def _read(repo_root, path):
    # Collapse whitespace so line-wrapped prose still matches phrases.
    return re.sub(r"\s+", " ", (repo_root / path).read_text())


def test_readme_has_how_to_run_locally(repo_root):
    text = _read(repo_root, "README.md").lower()
    assert "run locally" in text or "how to run" in text
    assert "pytest" in text


def test_readme_has_how_the_crew_starts(repo_root):
    text = _read(repo_root, "README.md").lower()
    assert "how the crew starts" in text or "crew starts" in text


def test_readme_states_first_task_is_building_itself(repo_root):
    text = _read(repo_root, "README.md")
    assert "first task" in text.lower()
    assert "itself" in text


def test_readme_has_ghcr_flow(repo_root):
    text = _read(repo_root, "README.md")
    assert GHCR_IMAGE in text
    assert UPDATE_CMD in text
    assert "packages: write" in text
    assert "GITHUB_TOKEN" in text


def test_readme_states_auto_deploy(repo_root):
    text = _read(repo_root, "README.md").lower()
    assert "deploys automatically" in text
    assert "deploy job" in text
    assert "waits for ci to pass" in text


def test_crew_instructions_states_auto_deploy(repo_root):
    text = _read(repo_root, "docs/crew-instructions.md").lower()
    assert "deploys automatically" in text
    assert "deploy job" in text
    assert "waits for ci to pass" in text


def test_readme_notes_package_must_be_public(repo_root):
    text = _read(repo_root, "README.md").lower()
    assert "public" in text and "first push" in text


def test_crew_instructions_has_ghcr_flow(repo_root):
    text = _read(repo_root, "docs/crew-instructions.md")
    assert GHCR_IMAGE in text
    assert UPDATE_CMD in text
    assert "packages: write" in text
    lower = text.lower()
    assert "must not attempt a direct ghcr push" in lower
    assert "actions read-only" in lower or "actions read" in lower


def test_crew_instructions_forbids_workflow_edits(repo_root):
    text = _read(repo_root, "docs/crew-instructions.md").lower()
    assert ".github/workflows" in text
    assert "human-only" in text
    assert "no workflows permission" in text
    assert "proposed" in text


def test_deploy_sh_keeps_crew_image_and_env_capacities(repo_root):
    deploy = _read(repo_root, "infra/deploy.sh")
    assert "CREW_CONTAINER_IMAGE" in deploy
    assert "rev-parse HEAD" in deploy
    assert "GPT_SOL_CAPACITY" in deploy
    params = _read(repo_root, "infra/main.bicepparam")
    # Capacities vary via the environment, so assert a whole number, not a value.
    assert re.search(
        r"int\(readEnvironmentVariable\('GPT_SOL_CAPACITY', '\d+'\)\)", params
    )
    assert re.search(
        r"int\(readEnvironmentVariable\('GPT_MINI_CAPACITY', '\d+'\)\)", params
    )
    assert re.search(
        r"int\(readEnvironmentVariable\('GPT_ASTRA_CAPACITY', '\d+'\)\)", params
    )
    assert re.search(
        r"int\(readEnvironmentVariable\('CLAUDE_CAPACITY', '\d+'\)\)", params
    )
    assert "GPT_ASTRA_CAPACITY" in deploy
    assert "readEnvironmentVariable('CREW_CONTAINER_IMAGE'" in params
    readme = _read(repo_root, "README.md").lower()
    assert "keeps the crew running" in readme
    assert "a capacity raised only live by cli is reset by the next deploy run" in readme


def test_bicep_chains_model_deployments(repo_root):
    # The Cognitive Services RP takes one write at a time per parent
    # account, so parallel model PUTs race (RequestConflict). The four
    # GPT deployments must wait for each other in declaration order,
    # so one run installs all of them; Sonnet is on a separate
    # account and stays out of the chain.
    bicep = _read(repo_root, "infra/main.bicep")
    for resource, predecessor in (
        ("solDeployment", "miniDeployment"),
        ("lunaDeployment", "solDeployment"),
        ("astraDeployment", "lunaDeployment"),
    ):
        assert re.search(
            r"resource %s .*?dependsOn: \[ %s \]" % (resource, predecessor),
            bicep,
        ), f"{resource} must wait for {predecessor}"
    assert re.search(
        r"resource sonnetDeployment .*?dependsOn: \[ claudeProject \]", bicep
    )


def test_deploy_sh_skips_matching_models(repo_root):
    # Check-first: deploy.sh lists the live model deployments and
    # skips each GPT model that already matches the template with its
    # per-model toggle, instead of re-PUTing them every run; when all
    # of them match, the model step is skipped (deployModels=false).
    # Sonnet has no per-model toggle: a Sonnet mismatch means a full
    # deploy, and it is not wanted at all when the organization name
    # is unset.
    deploy = _read(repo_root, "infra/deploy.sh")
    assert "cognitiveservices account deployment list" in deploy
    assert "deployModels=false" in deploy
    for flag in (
        "deployMini=false",
        "deploySol=false",
        "deployLuna=false",
        "deployAstra=false",
    ):
        assert flag in deploy
    assert "mini match" in deploy
    assert "sonnet not-wanted" in deploy
    assert "sonnet mismatch" in deploy
    # A Sonnet mismatch means a full deploy: the GPT skip flags are
    # cleared, not passed alongside it.
    assert "SKIP_ARGS=()" in deploy


def test_bicep_has_per_model_toggles(repo_root):
    # Each GPT deployment has its own bool toggle (default true),
    # gated with the master switch; the chain order is unchanged
    # (see test_bicep_chains_model_deployments). Sonnet keeps the
    # master switch and the organization-name condition only.
    bicep = _read(repo_root, "infra/main.bicep")
    for param in ("deployMini", "deploySol", "deployLuna", "deployAstra"):
        assert re.search(r"param %s bool = true" % param, bicep), param
    for resource, toggle in (
        ("miniDeployment", "deployMini"),
        ("solDeployment", "deploySol"),
        ("lunaDeployment", "deployLuna"),
        ("astraDeployment", "deployAstra"),
    ):
        assert re.search(
            r"resource %s .*?if \(deployModels && %s\)" % (resource, toggle),
            bicep,
        ), f"{resource} must be gated on deployModels && {toggle}"
    assert re.search(
        r"resource sonnetDeployment .*?if \(deployModels && !empty\(claudeOrganizationName\)\)",
        bicep,
    )


def test_deploy_sh_pulls_before_deploying(repo_root):
    # The script pulls the checkout (git pull --rebase) before any
    # deploy step, targeting the repo root (it cds into infra/
    # below), and stops loudly — deploying nothing — when the pull
    # fails, so a stale template is never deployed.
    deploy = _read(repo_root, "infra/deploy.sh")
    assert "git pull --rebase" in deploy
    assert deploy.index("git pull --rebase") < deploy.index("az group create")
    assert "git -C" in deploy
    assert "Nothing was deployed" in deploy
    assert "stale" in deploy


def test_bicep_declares_diagnostic_settings(repo_root):
    bicep = _read(repo_root, "infra/main.bicep")
    assert "Microsoft.Insights/diagnosticSettings" in bicep
    # Foundry: mirrors the live hand-wired setting, same name and categories.
    assert "'foundry-to-loganalytics'" in bicep
    for category in ("Audit", "RequestResponse", "AzureOpenAIRequestUsage"):
        assert f"category: '{category}'" in bicep
    # Container environment: second channel into the console/system tables.
    assert "'cae-to-loganalytics'" in bicep
    assert "category: 'ContainerAppConsoleLogs'" in bicep
    assert "category: 'ContainerAppSystemLogs'" in bicep
    assert "workspaceId: logAnalytics.id" in bicep


def test_bicep_receiver_identity_is_least_privilege(repo_root):
    # #456: the receiver (container app) admits a delivery and starts
    # the work Job. It never calls a model and never posts a review,
    # so it holds no Cognitive Services access, no reviewer
    # credential, and no resource-group-wide grant — its secret reads
    # are scoped to its two secrets and its Job-start grant to the
    # work Job. The batch keeps the full runtime grants, and the
    # liveness Job keeps its own recovery grants.
    bicep = _read(repo_root, "infra/main.bicep")
    # The over-broad app grants are gone.
    for gone in (
        "crewVaultAccess",
        "crewGptAccess",
        "crewClaudeAccess",
        "crewRgAccess",
    ):
        assert gone not in bicep, gone
    # The app's own resource carries only its two secrets — no
    # reviewer credential anywhere in it.
    app = bicep[bicep.index("resource crewApp "):bicep.index("resource crewJob ")]
    assert "reviewergithubtoken" not in app
    assert "REVIEWER_GITHUB_TOKEN" not in app
    assert app.count("secretRef: 'githubtoken'") == 2
    assert "secretRef: 'webhooksecret'" in app
    # The reviewer credential stays with the work Job only.
    assert bicep.count("reviewergithubtoken") == 2
    assert bicep.count("REVIEWER_GITHUB_TOKEN") == 1
    # Secret reads are scoped to the two secrets the receiver uses.
    for resource, secret, var in (
        ("crewAppWebhookSecretAccess", "github-webhook-secret", "webhookSecret"),
        (
            "crewAppGithubTokenSecretAccess",
            "foundry-agent-crew-gh-pat-repo",
            "githubTokenSecret",
        ),
    ):
        assert re.search(
            r"resource %s 'Microsoft.KeyVault/vaults/secrets@2023-07-01' existing = \{ parent: vault name: '%s' \}"
            % (var, secret),
            bicep,
        ), var
        assert re.search(
            r"resource %s .*?scope: %s .*?keyVaultSecretsUserRoleId"
            % (resource, var),
            bicep,
        ), resource
    # Job start is Contributor scoped to the work Job, not the group.
    assert re.search(
        r"resource crewAppJobStartAccess .*?scope: crewJob .*?contributorRoleId",
        bicep,
    )
    assert "guid(resourceGroup().id, crewApp.id, contributorRoleId)" not in bicep
    # The batch keeps the full runtime grants.
    for kept in (
        "crewJobVaultAccess",
        "crewJobGptAccess",
        "crewJobTableAccess",
        "crewJobSelfAccess",
    ):
        assert kept in bicep, kept
    # Recovery still works: the liveness Job keeps its own grants.
    assert "livenessJobTableAccess" in bicep
    assert "livenessJobStartAccess" in bicep
    # The receiver still writes the ledger Table.
    assert "crewTableAccess" in bicep


def test_crew_instructions_has_feedback_rule(repo_root):
    text = _read(repo_root, "docs/crew-instructions.md").lower()
    assert "never blocks waiting" in text
    assert '"done"' in text or "done" in text
    assert "github issues" in text


def test_crew_instructions_has_roles_and_gates(repo_root):
    text = _read(repo_root, "docs/crew-instructions.md").lower()
    for role in ("planner", "builder", "reviewer", "merger"):
        assert role in text
    assert "reviewer sign-off" in text or "sign-off" in text


def test_ponytail_has_all_six_rungs(repo_root):
    text = _read(repo_root, "ponytail.md").lower()
    for rung in (
        "does it need to exist",
        "reuse the codebase",
        "stdlib",
        "installed dep",
        "one line",
        "minimum that works",
    ):
        assert rung in text, f"missing Ponytail rung: {rung}"


def test_ponytail_has_never_cut_rules(repo_root):
    text = _read(repo_root, "ponytail.md").lower()
    for item in (
        "trust-boundary validation",
        "data-loss",
        "security",
        "accessibility",
    ):
        assert item in text, f"missing never-cut item: {item}"


def test_ponytail_has_no_abstraction_for_later(repo_root):
    text = _read(repo_root, "ponytail.md").lower()
    assert "for later" in text
    assert "deletion beats addition" in text


def test_ponytail_has_shortcut_marking(repo_root):
    text = _read(repo_root, "ponytail.md")
    assert "shortcut:" in text
    assert "when to upgrade" in text.lower()


def test_ponytail_has_skipped_and_risk_rule(repo_root):
    text = _read(repo_root, "ponytail.md").lower()
    assert "skipped" in text
    assert "not checked" in text
    assert "risk" in text


def test_ponytail_has_convention_first(repo_root):
    text = _read(repo_root, "ponytail.md").lower()
    assert "established convention" in text
    assert "a new pattern only when convention fails" in text


def test_ponytail_has_one_small_test_rule(repo_root):
    text = _read(repo_root, "ponytail.md").lower()
    assert "one small test" in text


def test_agents_md_points_at_ponytail(repo_root):
    text = _read(repo_root, "AGENTS.md")
    assert "ponytail.md" in text
    lower = text.lower()
    assert "reviewer" in lower and "ponytail" in lower


def test_crew_instructions_points_at_ponytail(repo_root):
    text = _read(repo_root, "docs/crew-instructions.md")
    assert "ponytail.md" in text
    assert "Reviewer" in text


def test_crew_instructions_names_verified_sequential_api(repo_root):
    """Sequential entry points as verified against installed 1.26.0."""
    text = _read(repo_root, "docs/crew-instructions.md")
    assert "agent_framework.orchestrations" in text
    assert "SequentialBuilder" in text
    assert "chain_only_agent_responses" in text
    # The doc must state the negatives explicitly — no magentic module,
    # no ChatAgent — so nobody writes them from memory.
    lower = text.lower()
    assert "there is no `agent_framework.magentic` module" in lower
    assert "there is no `chatagent` in 1.26.0" in lower


def test_crew_instructions_states_classic_endpoint(repo_root):
    """The instructions name the classic endpoint and the proven API
    version — the Foundry project endpoint story is gone."""
    text = _read(repo_root, "docs/crew-instructions.md")
    assert "OpenAIChatClient" in text
    assert "azure_endpoint" in text
    assert 'api_version="preview"' in text
    assert "FoundryChatClient" not in text
    assert "UNVERIFIED" not in text


def test_docs_never_refer_to_john_in_third_person(repo_root):
    """Docs address the reader as "you" — never "John" as a third party."""
    for path in ("README.md", "AGENTS.md", "ponytail.md", "docs/crew-instructions.md"):
        text = _read(repo_root, path)
        assert not re.search(r"\bJohn\b", text), f"{path} refers to John by name"


def test_planner_skill_names_audit(repo_root):
    """The planner folds the audit into the amended plan."""
    text = _read(repo_root, "skills/planner/SKILL.md")
    assert "audit" in text.lower()
    assert "amended plan" in text
    assert "single decision point" in text


def test_documented_behavior_examples_pass_the_plan_gate(repo_root):
    from conftest import require_crew

    check = require_crew("orchestration")._behavior_problem
    for path in ("docs/crew-instructions.md", "skills/planner/SKILL.md"):
        text = (repo_root / path).read_text()
        examples = re.findall(r"^```gherkin\n(Behavior:\n.*?)^```$", text, re.M | re.S)
        assert len(examples) == 1, path
        assert check(examples[0]) is None, path


def test_reviewer_skill_names_first_failure_audit(repo_root):
    """The reviewer skill carries the part 2 BDD check: on a failing
    test it states what the test asserts and whether that follows
    from the issue's goal, and a test asserting an incidental
    property of its setup gets a finding naming the test as wrong,
    not the implementation, with where the fix belongs."""
    text = _read(repo_root, "skills/reviewer/SKILL.md")
    assert "BDD" in text
    assert "what the test asserts" in text
    assert "issue's goal" in text
    assert "incidental" in text
    assert "the test is wrong" in text
    assert "where the fix belongs" in text


def test_reviewer_skill_audits_test_diffs_first(repo_root):
    """The reviewer skill requires auditing the test diffs before
    the src diffs, and a weakened assertion names the test and
    blocks sign-off — it is never a residual risk to note and
    approve. It also defines a weakened test by the property under
    test: a real behavior change the old version would catch and
    the new one would miss, not the removal of an assertion about
    an incidental."""
    text = _read(repo_root, "skills/reviewer/SKILL.md")
    assert "Audit the test diffs first" in text
    assert "weakened assertion" in text
    assert "names the test and" in text
    assert "blocks sign-off" in text
    assert "asserts less about the property under test" in text
    assert "a real behavior change" in text
    assert "Removing an assertion about an incidental" in text
    assert "is not a weakening" in text
    assert "Removing a payload check" in text


def test_reviewer_skill_second_review_keeps_acceptance_criteria(repo_root):
    """The reviewer skill's second-review rule keeps the
    acceptance-criteria clause, and the cost anchor names the $3
    per-task cap as the ceiling, not the typical rework cost."""
    text = _read(repo_root, "skills/reviewer/SKILL.md")
    assert "violates the task's acceptance criteria" in text
    assert "roughly $3" not in text
    assert "30 minutes per rework" not in text
    assert "the $3 per-task cap is the ceiling" in text
    assert "typically costs well under $1" in text


def test_reviewer_skill_reads_issue_and_plan(repo_root):
    """The reviewer skill requires reading the source issue and the
    latest plan comment with read_issue before signing off, and
    checking the PR against the issue's acceptance criteria and the
    plan's Behavior section."""
    text = _read(repo_root, "skills/reviewer/SKILL.md")
    assert "read the source issue and the latest plan comment with read_issue" in text
    assert "issue's acceptance criteria and the plan's Behavior section" in text


def test_reviewer_skill_requires_gherkin_acceptance_tests(repo_root):
    """The reviewer skill requires Gherkin acceptance tests when the
    issue's acceptance criteria are in Gherkin — a PR whose issue
    acceptance is Gherkin cannot land with only plain-pytest
    acceptance tests. Wiring-level tests stay in plain pytest."""
    text = _read(repo_root, "skills/reviewer/SKILL.md")
    assert "acceptance tests must be Gherkin too" in text
    assert ".feature" in text
    assert "cannot land with only plain-pytest acceptance tests" in text
    assert "Wiring-level tests stay in plain pytest" in text


def test_roles_note_names_auditor_sol_and_reviewer_luna(repo_root):
    """The Roles-table note names GPT-6.2 Sol for the Auditor and
    GPT-6 Luna for the Reviewer, and lists the per-role effort env
    vars."""
    text = _read(repo_root, "docs/crew-instructions.md")
    assert "GPT-6 Luna for the Reviewer" in text
    assert "GPT-6.2 Sol for the Auditor" in text
    assert "CREW_MODEL_AUDITOR=gpt-6-2-sol" in text
    assert "CREW_MODEL_PLANNER_EFFORT" in text
    assert "CREW_MODEL_BUILDER_EFFORT" in text
    assert "CREW_MODEL_MERGER_EFFORT" in text


def test_crew_instructions_names_part2_routing(repo_root):
    """The operating instructions describe the part 2 machinery: the
    shared code registry, loop detection, the audit turn, the
    reshaped retry, and the cap/loop/question-only stall semantics."""
    text = _read(repo_root, "docs/crew-instructions.md")
    assert "shared registry" in text
    assert "crew/codes.py" in text
    assert "loop" in text.lower()
    assert "audit turn" in text
    assert "at most 3 times" in text
    assert "task_loop_detected" in text or "detects a loop" in text


def test_architecture_states_entry_routing(repo_root):
    """The architecture contract (issue #482, decision #454): the
    router consults verified PR state at task entry, before the
    first model turn — it no longer says the table is consulted in
    the verification-request branch only."""
    text = _read(repo_root, "docs/architecture.md")
    assert "consults verified PR state at task entry" in text
    assert "verification-request branch only" not in text
    assert "entry default is planner-first" not in text
