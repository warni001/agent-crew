import re

from pytest_bdd import given, scenario, then, when


@scenario(
    "features/models_deployments.feature",
    "Models sentence names Luna for the reviewer and Sol for the auditor",
)
def test_models_document_live_deployments():
    pass


@given("docs/crew-instructions.md", target_fixture="instructions")
def instructions(repo_root):
    return (repo_root / "docs/crew-instructions.md").read_text()


@when("the Models section is read", target_fixture="models")
def models(instructions):
    _, section = instructions.split("\n## Models\n", 1)
    return " ".join(section.split("\n## ", 1)[0].split())


@then("it names Luna for the reviewer")
def luna_for_reviewer(models):
    assert "GPT-6 Luna (`gpt-6-luna`) is deployed for the reviewer" in models


@then("it names Sol for the auditor")
def sol_for_auditor(models):
    assert "GPT-6.2 Sol (`gpt-6-2-sol`) for the auditor" in models


@then("it does not state that Luna is deployed for the auditor")
def not_luna_for_auditor(models):
    assert not re.search(
        r"GPT-6 Luna \(`gpt-6-luna`\) is deployed for the (?:reviewer and )?auditor\b",
        models,
    )
