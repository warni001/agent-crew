"""Targeted edit tool: view/create/str_replace/insert, exact-match fail-loud.

Contract (issue #199): the builder edits files only with the edit
tool. A context mismatch fails loudly — zero matches (stale read) or
more than one (ambiguous) — so a stale change never lands.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from conftest import require_crew


@pytest.fixture
def tools_mod():
    return require_crew("tools")


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _write(workdir: Path, name: str, text: str) -> Path:
    path = workdir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_view_file_numbers_lines(tools_mod, workdir):
    _write(workdir, "a.py", "x = 1\ny = 2\n")
    assert tools_mod.view_file("a.py") == "1: x = 1\n2: y = 2"


def test_view_file_range(tools_mod, workdir):
    _write(workdir, "a.py", "a\nb\nc\nd\n")
    assert tools_mod.view_file("a.py", 2, 3) == "2: b\n3: c"


def test_view_file_rejects_bad_range(tools_mod, workdir):
    _write(workdir, "a.py", "a\n")
    with pytest.raises(ValueError):
        tools_mod.view_file("a.py", 0)
    with pytest.raises(ValueError):
        tools_mod.view_file("a.py", 2)


def test_create_file_and_refuses_existing(tools_mod, workdir):
    assert tools_mod.create_file("new.py", "x = 1\n") == "created new.py (6 bytes)"
    assert (workdir / "new.py").read_text() == "x = 1\n"
    with pytest.raises(ValueError, match="already exists"):
        tools_mod.create_file("new.py", "y = 2\n")


def test_edit_file_replaces_exactly_once(tools_mod, workdir):
    _write(workdir, "a.py", "x = 1\ny = 2\n")
    assert tools_mod.edit_file("a.py", "x = 1", "x = 10") == "edited a.py"
    assert (workdir / "a.py").read_text() == "x = 10\ny = 2\n"


def test_edit_file_fails_on_no_match(tools_mod, workdir):
    _write(workdir, "a.py", "x = 1\n")
    with pytest.raises(ValueError, match="no match"):
        tools_mod.edit_file("a.py", "x = 2", "x = 3")


def test_edit_file_fails_on_multiple_matches(tools_mod, workdir):
    _write(workdir, "a.py", "x = 1\nx = 1\n")
    with pytest.raises(ValueError, match="matches 2 times"):
        tools_mod.edit_file("a.py", "x = 1", "x = 2")


def test_insert_file_after_line(tools_mod, workdir):
    _write(workdir, "a.py", "a\nc\n")
    assert tools_mod.insert_file("a.py", 1, "b") == "inserted after line 1 in a.py"
    assert (workdir / "a.py").read_text() == "a\nb\nc\n"


def test_insert_file_at_top_and_rejects_out_of_range(tools_mod, workdir):
    _write(workdir, "a.py", "a\n")
    tools_mod.insert_file("a.py", 0, "top")
    assert (workdir / "a.py").read_text() == "top\na\n"
    with pytest.raises(ValueError, match="outside"):
        tools_mod.insert_file("a.py", 5, "x")


def test_edit_tools_refuse_paths_outside_repo(tools_mod, workdir):
    with pytest.raises(ValueError, match="outside the repo"):
        tools_mod.edit_file("../escape.py", "a", "b")
    with pytest.raises(ValueError, match="outside the repo"):
        tools_mod.create_file("../escape.py", "x")
    with pytest.raises(ValueError, match="outside the repo"):
        tools_mod.view_file("../escape.py")
