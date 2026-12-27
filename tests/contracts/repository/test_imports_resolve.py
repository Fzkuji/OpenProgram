"""Every import of ``openprogram`` inside the package names something that exists.

When a module is renamed or a name dropped, an import of the old one can stay
behind. At the top of a file it breaks the first start. Inside a function it
breaks only when that function runs, and an ``except Exception`` around it
turns the feature off without a word: staging in the Review pane was off that
way from the day it was added.

The scan reads every module as source and imports nothing, so it sees imports
inside functions and ``try``, relative imports, and string imports through
``importlib.import_module`` and ``__import__``. What is imported must be a
module of the package (a folder of modules without an ``__init__`` is one) or a
name the module binds when it loads. A module with its own ``__getattr__`` or a
star import decides its names when it runs, so any name of it passes.
"""
from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

import pytest

from scripts.testing.file_facts import scan_files

ROOT = Path(__file__).resolve().parents[3]

# (file, what it imports) -> why it may stay dead for now.
KNOWN_DEAD: dict[tuple[str, str], str] = {}

_DEFINITIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def _statements(body: list[ast.stmt], *, inside: bool, typing: bool = False) -> Iterator[tuple[ast.stmt, bool]]:
    """Every statement in order, with whether only a type checker reads it
    (``if TYPE_CHECKING:``); those in functions and classes when ``inside``."""
    for node in body:
        yield node, typing
        if isinstance(node, _DEFINITIONS) and not inside:
            continue
        test = getattr(node, "test", None)
        checking = isinstance(node, ast.If) and "TYPE_CHECKING" in (getattr(test, "id", ""), getattr(test, "attr", ""))
        yield from _statements(getattr(node, "body", []), inside=inside, typing=typing or checking)
        for part in (*getattr(node, "handlers", ()), *getattr(node, "cases", ())):
            yield from _statements(part.body, inside=inside, typing=typing)
        for field in ("orelse", "finalbody"):
            yield from _statements(getattr(node, field, []), inside=inside, typing=typing)


def _names(node: ast.stmt, context: type[ast.expr_context]) -> set[str]:
    """The names ``node`` itself stores or deletes, without the blocks inside it."""
    blocks = (ast.stmt, ast.excepthandler, ast.match_case)
    return {
        part.id for child in ast.iter_child_nodes(node) if not isinstance(child, blocks)
        for part in ast.walk(child) if isinstance(part, ast.Name) and isinstance(part.ctx, context)
    }


def _bindings(tree: ast.Module) -> tuple[set[str], set[str]]:
    """The names a module has once it is loaded, and those only a type checker sees."""
    loaded: set[str] = set()
    checked: set[str] = set()
    for node, typing in _statements(tree.body, inside=False):
        names = checked if typing else loaded
        if isinstance(node, _DEFINITIONS):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update(alias.asname or alias.name.partition(".")[0] for alias in node.names)
        elif isinstance(node, ast.Delete):
            names -= _names(node, ast.Del)
        elif not (isinstance(node, ast.AnnAssign) and node.value is None):  # ``x: int`` alone binds nothing
            names |= _names(node, ast.Store)
    return loaded, checked


def _imports(package: str, tree: ast.Module, source: str) -> Iterator[tuple[int, str, str, bool]]:
    """``(line, module, name, read by type checkers only)`` for everything the
    module imports, the name empty for a module imported whole."""
    for node, typing in _statements(tree.body, inside=True):
        if isinstance(node, ast.Import):
            yield from ((node.lineno, alias.name, "", typing) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level:
                parents = package.split(".")
                above = len(parents) - node.level + 1
                module = ".".join(filter(None, [*parents[:above], module])) if above > 0 else "." * node.level + module
            yield from ((node.lineno, module, alias.name, typing) for alias in node.names)
    if "import_module" in source or "__import__" in source:
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
                called = getattr(node.func, "id", getattr(node.func, "attr", ""))
                if called in {"import_module", "__import__"} and isinstance(node.args[0].value, str):
                    yield node.lineno, node.args[0].value, "", False


def _module_facts(file: str, source: str) -> dict:
    path = Path(file)
    package = ".".join(path.parent.parts)
    tree = ast.parse(source, filename=file)
    loaded, checked = _bindings(tree)
    return {
        "module": package if path.name == "__init__.py" else f"{package}.{path.stem}",
        "loaded": sorted(loaded),
        "checked": sorted(checked),
        "imports": [list(entry) for entry in _imports(package, tree, source)],
    }


def dead_imports(root: Path) -> list[tuple[str, int, str]]:
    """``(file, line, what it imports)`` for every import of the package below
    ``root`` that names nothing."""
    bindings: dict[str, tuple[set[str], set[str]]] = {}
    imports = {}
    sources = ((path.relative_to(root).as_posix(), path.read_text(encoding="utf-8"))
               for path in sorted((root / "openprogram").rglob("*.py")))
    for name, facts in scan_files(sources, _module_facts, checker=__file__):
        bindings[facts["module"]] = set(facts["loaded"]), set(facts["checked"])
        imports[name] = facts["imports"]
    folders = {name.rsplit(".", level)[0] for name in bindings for level in range(1, name.count(".") + 1)}
    importable = bindings.keys() | folders

    def exists(module: str, name: str, typing: bool) -> bool:
        if module not in importable:
            return False
        if name in {"", "*"} or f"{module}.{name}" in importable:
            return True
        loaded, checked = bindings.get(module, (set(), set()))
        return bool({name, "__getattr__", "*"} & loaded) or (typing and name in checked)

    return sorted({
        (file, line, f"{module}.{name}" if name and module in importable else module)
        for file, found in imports.items() for line, module, name, typing in found
        if module.partition(".")[0] in {"openprogram", ""} and not exists(module, name, typing)
    })


@pytest.fixture(scope="module")
def dead() -> dict[tuple[str, str], int]:
    return {(file, target): line for file, line, target in dead_imports(ROOT)}


def test_every_import_names_something_that_exists(dead):
    found = [f"  {file}:{line}: {target}" for (file, target), line in dead.items() if (file, target) not in KNOWN_DEAD]
    assert not found, (
        "these imports name a module or a name that does not exist. Import it from where it is now, then "
        "run the feature behind it: it has been failing, or an except has kept it off:\n" + "\n".join(found)
    )


def test_every_known_dead_import_is_still_dead(dead):
    repaired = [f"  {file}: {target}" for file, target in KNOWN_DEAD if (file, target) not in dead]
    assert not repaired, "repaired imports: take them out of KNOWN_DEAD:\n" + "\n".join(repaired)


# The scan itself, on a small package.

IMPL = """\
import os.path
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from decimal import Decimal
try:
    import json as parser
except ImportError as missing:
    parser = None
for first in ():
    second, (third, *fourth) = first
with open(os.devnull) as handle:
    pass
shown: int = 1
announced: int
dropped = 1
del dropped
class Kind:
    inner = 1
def made():
    local = 1
"""


@pytest.fixture
def package(tmp_path: Path, monkeypatch) -> Path:
    # A small synthetic package must not replace the snapshot of the real package.
    monkeypatch.setattr("scripts.testing.file_facts.cache_folder", lambda: tmp_path / "facts")
    for file, source in {
        "__init__.py": "",
        "part/__init__.py": "from .impl import shown\n",
        "part/impl.py": IMPL,
        "lazy.py": "def __getattr__(name):\n    raise AttributeError(name)\n",
        "star.py": "from json import *\n",
        "folder/inside.py": "",
    }.items():
        path = tmp_path / "openprogram" / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("statement, target", [
    ("import openprogram.gone", "openprogram.gone"),
    ("import openprogram.part.shown", "openprogram.part.shown"),
    ("from openprogram.gone import name", "openprogram.gone"),
    ("from openprogram.part import gone", "openprogram.part.gone"),
    ("from openprogram.folder import gone", "openprogram.folder.gone"),
    ("from . import gone", "openprogram.gone"),
    ("from .gone import name", "openprogram.gone"),
    ("from ..gone import name", "..gone"),
    ("importlib.import_module('openprogram.gone')", "openprogram.gone"),
    *((f"from .part.impl import {name}", f"openprogram.part.impl.{name}")
      for name in ("announced", "dropped", "missing", "inner", "local", "Decimal")),
])
def test_a_dead_import_is_found_in_a_function_and_a_try(package, statement, target):
    (package / "openprogram" / "user.py").write_text(
        f"def available():\n    try:\n        {statement}\n    except Exception:\n        return False\n",
        encoding="utf-8")
    assert dead_imports(package) == [("openprogram/user.py", 3, target)]


def test_an_import_that_works_is_not_reported(package):
    (package / "openprogram" / "user.py").write_text("""\
import importlib
import json
import openprogram.part.impl as impl
from json import whatever
from openprogram import folder, part
from openprogram.folder import inside
from openprogram.lazy import anything
from openprogram.part import impl, shown
from openprogram.part.impl import Kind, first, fourth, handle, made, os, parser, second, third
from openprogram.star import loads
from . import part
from .folder.inside import *
if TYPE_CHECKING:
    from .part.impl import Decimal
importlib.import_module("openprogram.part")
importlib.import_module(json.name)
""", encoding="utf-8")
    assert dead_imports(package) == []


def test_unchanged_import_is_rechecked_when_the_target_changes(package):
    folder = package / "openprogram"
    (folder / "user.py").write_text("\nfrom .added import answer\n", encoding="utf-8")
    target = folder / "added.py"
    assert dead_imports(package) == [("openprogram/user.py", 2, "openprogram.added")]
    target.write_text("answer = 1\n", encoding="utf-8")
    assert dead_imports(package) == []
    target.write_text("other = 1\n", encoding="utf-8")
    assert dead_imports(package) == [("openprogram/user.py", 2, "openprogram.added.answer")]
    target.unlink()
    assert dead_imports(package) == [("openprogram/user.py", 2, "openprogram.added")]
