import ast
import asyncio
from importlib import import_module

from pytest_bdd import given, scenarios, then, when

scenarios("features/shared_fake_agent.feature")


@given("the three test modules that previously defined FakeAgent", target_fixture="modules")
@given("the FakeAgent exposed by each of the three test modules", target_fixture="modules")
def fake_agent_modules():
    return ("test_builder_gate", "test_sequential", "test_observability")


@when("Python class definitions under tests are inspected", target_fixture="definitions")
def inspect_definitions(repo_root):
    return [
        path.relative_to(repo_root).as_posix()
        for path in sorted((repo_root / "tests").rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_bytes(), filename=str(path)))
        if isinstance(node, ast.ClassDef) and node.name == "FakeAgent"
    ]


@then("only tests/fake_agent.py defines FakeAgent")
def check_single_definition(definitions):
    # Keep repeated paths so a second definition in the helper fails too.
    assert definitions == ["tests/fake_agent.py"]


@then("all three modules import the shared class")
def check_shared_class(modules):
    from fake_agent import FakeAgent

    for name in modules:
        assert import_module(name).FakeAgent is FakeAgent, name


@when("each fake runs with a session", target_fixture="runs")
def run_fakes(modules):
    runs = {}
    for name in modules:
        fake = import_module(name).FakeAgent(["first reply", "second reply"])
        sessions = (fake.create_session(), fake.create_session())
        assert sessions[0] is not sessions[1], name
        for session in sessions:
            asyncio.run(fake.run([], session=session))
        runs[name] = fake, sessions
    return runs


@then("each fake records the exact supplied session")
def check_recorded_sessions(runs):
    for name, (fake, sessions) in runs.items():
        # Guard against missing or duplicate entries: one per run, in order.
        assert len(fake.sessions) == len(sessions), name
        for recorded, supplied in zip(fake.sessions, sessions):
            assert recorded is supplied, name


@given(
    "the existing FakeAgent import paths through test_sequential and test_observability",
    target_fixture="legacy_paths",
)
def legacy_import_paths():
    return ("test_sequential", "test_observability")


@when("FakeAgent is imported through those paths", target_fixture="legacy_classes")
def import_legacy_classes(legacy_paths):
    return {name: import_module(name).FakeAgent for name in legacy_paths}


@then("both paths expose the same FakeAgent class as test_builder_gate")
def check_legacy_classes(legacy_classes):
    from test_builder_gate import FakeAgent

    for name, cls in legacy_classes.items():
        assert cls is FakeAgent, name
