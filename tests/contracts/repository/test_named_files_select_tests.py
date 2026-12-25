"""A test that names a file outside the import graph runs when that file changes.

Applications, workflows and lockfiles are imported by nothing in Python. A test
reads them by path, and the selector has to know: for a long time a change to a
workflow or to the desktop application ran none of the tests written for it.
The names are looked for here in the text of each test, not with the selector's
own reading, on the repository as it is.
"""
from __future__ import annotations

import ast
from pathlib import Path
import re
import sys
import time

import pytest

from scripts.testing.affected_tests import (
    Graphs, _git, is_live_test, is_python_test, repository_files, select,
)

ROOT = Path(__file__).resolve().parents[3]
_PATH = re.compile(r"(?<![\w@.\-/])/?((?:apps|\.github|website)/[\w@.\-+()\[\]/]+)")


def _named_in_code(source: str) -> set[str]:
    """Paths in the strings of a test, without comments and docstrings."""
    tree = ast.parse(source)
    documented = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}
    return {path.rstrip(".") for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in documented
            for path in _PATH.findall(node.value)}


@pytest.fixture(scope="module")
def graphs() -> tuple[list[str], Graphs]:
    files = repository_files(ROOT)
    return files, Graphs.of(ROOT, files)


def test_a_change_to_a_file_that_a_test_names_selects_that_test(graphs) -> None:
    files, known = graphs
    tracked = set(_git(ROOT, "ls-files", "--", "apps", ".github", "website"))
    users: dict[str, set[str]] = {}
    for test in filter(is_python_test, files):
        if not is_live_test(test) and re.search(r"apps/|\.github/|website/", source := (ROOT / test).read_text(encoding="utf-8")):
            for path in _named_in_code(source) & tracked:
                users.setdefault(path, set()).add(test)
    assert len(users) > 60, "the repository's tests name many such files; the search is broken"
    missed = {path: sorted(lost) for path, tests in sorted(users.items())
              if (lost := tests - set(select([path], ROOT, files, known).python_tests))}
    assert not missed


@pytest.mark.parametrize(("path", "test"), [
    # Built from the repository root in several steps, which the search above does not follow.
    ("uv.lock", "tests/component/core/test_interpreter_architecture.py"),
    (".github/workflows/ci.yml", "tests/contracts/repository/test_ci_test_layers.py"),
    ("apps/desktop/package.json", "tests/component/config/test_distribution_release/test_runtime_package.py"),
])
def test_a_path_built_in_steps_counts(graphs, path: str, test: str) -> None:
    files, known = graphs
    selection = select([path], ROOT, files, known)
    assert test in selection.python_tests
    assert path not in selection.uncovered


def test_a_web_file_the_terminal_imports_through_another_selects_its_suite(graphs) -> None:
    files, known = graphs
    path = "apps/web/lib/git/hosts.ts"
    assert select([path], ROOT, files, known).cli_changes == [path]


def test_a_selection_costs_under_three_seconds_once_the_files_are_read(graphs) -> None:
    """It ran twice per gate and parsed 4,700 files each time: 17 seconds of processor time."""
    files, _known = graphs
    began = time.process_time()
    select(["openprogram/runtime/agent/durable_steps.py", "apps/web/lib/keybindings/core.ts"], ROOT, files)
    # Opening the 7,000 files again costs Windows about 1.5 seconds more.
    assert time.process_time() - began < (6 if sys.platform == "win32" else 3)
