"""The one reading of the source that the test selector and the layer contracts share."""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts.testing import source_facts
from scripts.testing.source_facts import facts_of, package_modules, read_facts


@pytest.fixture
def store(monkeypatch, tmp_path: Path) -> Path:
    path = tmp_path / "facts.json"
    monkeypatch.setattr(source_facts, "_store", lambda: path)
    monkeypatch.setattr(source_facts, "_known", {})
    return path


def _package(root: Path, files: int = 30) -> None:
    folder = root / "openprogram"
    folder.mkdir()
    for number in range(files):
        (folder / f"part_{number}.py").write_text(f"from openprogram import part_{number + 1}\n", encoding="utf-8")


def _parsed(monkeypatch) -> list[str]:
    parsed: list[str] = []
    real = ast.parse
    monkeypatch.setattr(source_facts.ast, "parse", lambda source, filename="": parsed.append(filename) or real(source, filename))
    return parsed


def test_a_file_is_parsed_once_for_every_reader_and_process(store: Path, tmp_path: Path, monkeypatch) -> None:
    _package(tmp_path)
    parsed = _parsed(monkeypatch)
    first = package_modules(tmp_path)
    assert len(first) == len(parsed) == 30
    assert package_modules(tmp_path) == first
    source_facts._known.clear()  # another process starts with nothing in memory
    assert package_modules(tmp_path) == first
    assert len(parsed) == 30


def test_only_a_changed_file_is_parsed_again(store: Path, tmp_path: Path, monkeypatch) -> None:
    _package(tmp_path)
    package_modules(tmp_path)
    source_facts._known.clear()
    (tmp_path / "openprogram/part_3.py").write_text("import json\n", encoding="utf-8")
    parsed = _parsed(monkeypatch)
    facts = package_modules(tmp_path)
    assert parsed == ["openprogram/part_3.py"]
    assert [one.names for one in facts["openprogram/part_3.py"].imports] == [("json",)]


def test_a_damaged_store_is_written_anew(store: Path, tmp_path: Path) -> None:
    _package(tmp_path)
    store.write_text("{", encoding="utf-8")
    assert len(package_modules(tmp_path)) == 30
    assert store.stat().st_size > 100


def test_a_file_that_is_no_python_has_no_facts(store: Path, tmp_path: Path) -> None:
    (tmp_path / "broken.py").write_text("def (", encoding="utf-8")
    assert facts_of(tmp_path, ["broken.py", "missing.py"]) == {}


def test_every_form_of_import_is_read() -> None:
    facts = read_facts("openprogram/state/sample/module.py", (
        "import json, os.path\n"
        "from ...runtime.events import emit\n"
        "from . import near\n"
        "class Kind:\n"
        "    from openprogram import host\n"
        "def later():\n"
        "    importlib.import_module('openprogram.models')\n"
        "    __import__('openprogram.runtime')\n"
    ))
    assert [(one.line, sorted(one.modules()), one.loads) for one in facts.imports] == [
        (1, ["json", "os.path"], True),
        (2, ["openprogram.runtime.events", "openprogram.runtime.events.emit"], True),
        (3, ["openprogram.state.sample", "openprogram.state.sample.near"], True),
        (5, ["openprogram", "openprogram.host"], True),
        (7, ["openprogram.models"], False),
        (8, ["openprogram.runtime"], False),
    ]


@pytest.mark.parametrize(("source", "paths"), [
    ("ROOT = Path(__file__).resolve().parents[2]\nA = ROOT / 'apps' / 'web'\n(A / 'a.ts').read_text()\n", {"apps/web/a.ts"}),
    ("ROOT = Path(__file__).parents[2]\n(ROOT / 'uv.lock').read_text()\n", {"uv.lock"}),
    ("from tests.support.repository import ROOT\nROOT.joinpath('.github', 'workflows', 'ci.yml')\n", {".github/workflows/ci.yml"}),
    ("os.path.join(os.path.dirname(os.path.abspath(__file__)), 'data', 'one.json')\n", {"tests/unit/data/one.json"}),
    ("read(f'apps/desktop/{name}.json')\n(root / 'apps' / f'web/{name}').read()\n", {"apps/desktop", "apps/web"}),
    ("read('website/index.html')\n", {"website/index.html"}),
    ("run('cd apps/web && node apps/desktop/main.js')\n", {"apps/web", "apps/desktop/main.js"}),
    ("Path('package.json').read_text()\n", {"package.json"}),
    ("'''Reads apps/web/page.tsx.'''\n", set()),
    ("(tmp_path / 'package.json').write_text('')\n", set()),
    ("HERE = Path(__file__).parent\nfor one in HERE.glob('*.json'): pass\n", {"tests/unit"}),
])
def test_the_paths_a_file_names_are_read(source: str, paths: set[str]) -> None:
    found = set(read_facts("tests/unit/test_sample.py", source).paths)
    assert paths <= found
    if not paths:
        assert not found


def test_the_layer_contracts_do_not_read_the_package_themselves() -> None:
    """Eight contracts parsed 2,400 files each, in every gate."""
    root = Path(__file__).resolve().parents[3]
    contracts = root / "tests/contracts"
    names = {*(contracts / "repository").glob("test_*_below_*.py"), *(contracts / "repository").glob("test_layer_*.py"),
             contracts / "repository/test_runtime_layering.py", contracts / "repository/test_core_interface_imports.py",
             contracts / "agent/test_app_window_users.py"}
    assert len(names) == 8
    own = [path.name for path in names if "ast.parse" in path.read_text(encoding="utf-8")]
    assert not own, f"take the imports from scripts.testing.source_facts.package_modules: {own}"


def test_a_cold_scan_finishes_the_unparsed_files_if_the_pool_fails(monkeypatch):
    from concurrent import futures
    from concurrent.futures.process import BrokenProcessPool

    class Failed:
        def __init__(self, **kwargs):
            assert kwargs["max_workers"] == 2

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def map(self, read, items, **kwargs):
            yield read(items[0])
            raise BrokenProcessPool

    monkeypatch.setattr(futures, "ProcessPoolExecutor", Failed)
    sources = [(f"test_{index}.py", f"import mod_{index}".encode()) for index in range(300)]
    assert list(source_facts._parse(sources, 2)) == list(source_facts._parse(sources, 1))
