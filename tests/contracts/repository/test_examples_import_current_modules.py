"""The shipped examples import the host's modules where they are now.

An example is a Program copied from its own repository
(``scripts/publishing/sync-program-example.sh``), so a host module that
moves leaves it importing the old path, and the Program then fails to load
on every instance that installs it. Each ``from openprogram... import`` and
``import openprogram...`` in ``examples/`` names a module that exists.
"""
from __future__ import annotations

import ast
import importlib.util
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]


def _host_modules(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.level == 0 and (node.module or "").startswith("openprogram"):
            yield node.lineno, node.module
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("openprogram"):
                    yield node.lineno, alias.name


def test_every_host_import_in_the_examples_names_a_module_that_exists():
    missing = []
    for path in sorted((REPO / "examples").rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for line, module in _host_modules(tree):
            if importlib.util.find_spec(module) is None:
                missing.append(f"{path.relative_to(REPO)}:{line} {module}")
    assert not missing, "examples import host modules that no longer exist:\n" + "\n".join(missing)
