"""#458: the docs say SHA-only everywhere, and the Jobs image
statement matches the deploy configuration.

Every ``:latest`` mention left in the docs is a prohibition ("never
:latest"), never a claim that it is pushed or deployed. The deploy
job in ``crew-image.yml`` updates the app and the batch, liveness,
and smoke Jobs on merge; only the builder sandbox Job keeps the
image ``deploy.sh`` last applied (its executions still run the batch
image SHA — see ``crew/sandbox.py::open_sandbox``).
"""

import re

from pytest_bdd import given, scenarios, then, when

scenarios("features/consistent_image_tag_docs.feature")

DOCS = (
    "README.md",
    "AGENTS.md",
    "ponytail.md",
    "docs/architecture.md",
    "docs/crew-instructions.md",
)

# Phrases that present :latest as a published tag or as the deployed
# image. "Never deploy :latest" is the one legitimate deploy-verb
# mention, so that pattern carries a "never" lookbehind.
AFFIRMATIVE_LATEST = (
    r"alongside `:latest`",
    r"alongside :latest",
    r"and `:latest`",
    r"and :latest",
    r"push(?:es|ed|ing)? `:latest`",
    r"push(?:es|ed|ing)? :latest",
    r"(?<!never )deploy(?:s|ed|ing)? `:latest`",
    r"(?<!never )deploy(?:s|ed|ing)? :latest",
    r"to `:latest`",
    r"to :latest",
    r"(?:use|uses|used|runs?|running) `:latest`",
    r"(?:use|uses|used|runs?|running) :latest",
)


@given("the docs", target_fixture="docs")
def docs(repo_root):
    return {path: (repo_root / path).read_text() for path in DOCS}


@when('searched for ":latest"', target_fixture="latest_paragraphs")
def latest_paragraphs(docs):
    # Paragraphs, not lines: a "never :latest" warning wraps across
    # lines, and the prohibition is what the paragraph says.
    return [
        (path, paragraph)
        for path, text in docs.items()
        for paragraph in re.split(r"\n\s*\n", text)
        if ":latest" in paragraph
    ]


@then("no doc presents :latest as published or used")
def no_latest_as_published_or_used(latest_paragraphs):
    # Two checks, because neither alone catches the old contradiction:
    # the old AGENTS.md bullet said "alongside :latest" and "never
    # :latest" in the same paragraph, so a bare "never" guard passes
    # it. The claim patterns catch :latest listed as a published tag
    # or named as the deployed image; the "never" guard catches a
    # fresh claim with no prohibition anywhere nearby.
    for path, paragraph in latest_paragraphs:
        collapsed = re.sub(r"\s+", " ", paragraph)
        assert "never" in collapsed.lower(), (
            f"{path} presents :latest without a prohibition: "
            f"{collapsed.strip()[:160]}"
        )
        for pattern in AFFIRMATIVE_LATEST:
            assert not re.search(pattern, collapsed, re.IGNORECASE), (
                f"{path} presents :latest as published or used: "
                f"{collapsed.strip()[:160]}"
            )


@given(
    "the deploy job updates the app and the batch, liveness, and smoke Jobs",
    target_fixture="merge_deploy",
)
def merge_deploy(repo_root):
    workflow = (repo_root / ".github/workflows/crew-image.yml").read_text()
    updated = re.findall(
        r"az containerapp job update -g rg-agent-crew -n (\S+) \\\n\s+"
        r"--image ghcr\.io/warni001/agent-crew:sha-",
        workflow,
    )
    assert sorted(updated) == [
        "ca-agent-crew-job",
        "ca-agent-crew-liveness",
        "ca-agent-crew-smoke",
    ], updated
    return (repo_root / "docs/crew-instructions.md").read_text()


@when("the crew instructions describe a merge deploy", target_fixture="merge_deploy_text")
def merge_deploy_text(merge_deploy):
    return re.sub(r"\s+", " ", merge_deploy)


@then("only the builder sandbox Job keeps the image deploy.sh last applied")
def only_sandbox_keeps_deploy_sh_image(merge_deploy_text):
    assert "the four Jobs keep the image" not in merge_deploy_text
    assert "the batch, liveness, and smoke Jobs" in merge_deploy_text
    assert (
        "only the builder sandbox Job keeps the image `deploy.sh` last applied"
        in merge_deploy_text
    )
