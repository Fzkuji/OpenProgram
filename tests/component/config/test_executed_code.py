"""Tests are chosen by the code they executed.

Each case changes one place of a small product, whose tests were recorded in a
real pytest run, and names the test files that can notice.
"""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from scripts.testing import affected_tests, executed_code
from scripts.testing.source_units import Source, difference

ROOT = Path(__file__).resolve().parents[3]

FILES = {
    "openprogram/__init__.py": "",
    "openprogram/limits.py": "SMALL = 1\nLARGE = SMALL * 10\nUNUSED = 5\n",
    "openprogram/names.py": "from openprogram.limits import LARGE as MOST\n",
    "openprogram/parts.py": (
        "import json\nfrom functools import cache\nfrom pathlib import Path\n\n"
        "from openprogram.names import MOST\n\n\n"
        "def marked(function):\n    function.mark = True\n    return function\n\n\n"
        "def choose(value):\n"
        "    if value > 1:\n"
        "        return 'many'\n"
        "    result = 'one'\n"
        "    return result\n\n\n"
        "def capped(value):\n    return min(value, MOST)\n\n\n"
        "def read_table():\n    return json.loads((Path(__file__).parent / 'table.json').read_text())\n\n\n"
        "@cache\ndef table():\n    return read_table()\n\n\n"
        "def built():\n    return [1]\n\n\n"
        "_KNOWN = {}\n\n\n"
        "def known(name):\n    if name not in _KNOWN:\n        _KNOWN[name] = built()\n    return _KNOWN[name]\n\n\n"
        "def cases():\n    return [1]\n\n\n"
        "class Shape:\n    sides = 0\n\n"
        "    def name(self):\n        return 'shape'\n\n"
        "    def count(self):\n        return self.sides\n\n\n"
        "class Square(Shape):\n    sides = 4\n"),
    "openprogram/quoted.py": "def quoted():\n    return 'quoted'\n",
    "openprogram/plugin.py": "from openprogram.parts import marked\n\n\n@marked\ndef run():\n    return 1\n",
    "openprogram/program.py": "from openprogram.parts import choose\n\nprint(choose(1))\n",
    "openprogram/table.json": '{"a": 1}\n',
    "tests/conftest.py": "",
    "tests/unit/test_many.py": "from openprogram import parts\n\n\ndef test_it():\n    assert parts.choose(2) == 'many'\n",
    "tests/unit/test_one.py": "from openprogram import parts\n\n\ndef test_it():\n    assert parts.choose(1) == 'one'\n",
    "tests/unit/test_capped.py": "from openprogram import parts\n\n\ndef test_it():\n    assert parts.capped(99) == 10\n",
    # The second of these finds the table that the first one had read.
    "tests/unit/test_table_a.py": "from openprogram import parts\n\n\ndef test_it():\n    assert parts.table()['a'] == 1\n",
    "tests/unit/test_table_b.py": "from openprogram import parts\n\n\ndef test_it():\n    assert len(parts.table()) == 1\n",
    # Likewise for a table that a module keeps, and for the text of a module.
    "tests/unit/test_known_a.py": "from openprogram import parts\n\n\ndef test_it():\n    assert parts.known('x')\n",
    "tests/unit/test_known_b.py": "from openprogram import parts\n\n\ndef test_it():\n    assert len(parts.known('x')) == 1\n",
    "tests/unit/test_text_a.py": (
        "import inspect\n\nfrom openprogram.quoted import quoted\n\n\ndef test_it():\n    assert 'quoted' in inspect.getsource(quoted)\n"),
    "tests/unit/test_text_b.py": (
        "import inspect\n\nfrom openprogram.quoted import quoted\n\n\ndef test_it():\n    assert 'def' in inspect.getsource(quoted)\n"),
    "tests/unit/test_cases.py": (
        "import pytest\n\nfrom openprogram import parts\n\n\n"
        "@pytest.mark.parametrize('one', parts.cases())\ndef test_it(one):\n    assert one == 1\n"),
    "tests/unit/test_square.py": "from openprogram import parts\n\n\ndef test_it():\n    assert parts.Square().count() == 4\n",
    "tests/unit/test_plugin.py": "from openprogram import plugin\n\n\ndef test_it():\n    assert plugin.run() == 1\n",
    "tests/unit/test_program.py": (
        "import subprocess, sys\n\n\ndef test_it():\n"
        "    done = subprocess.run([sys.executable, '-m', 'openprogram.program'], capture_output=True, text=True,\n"
        "                          env={'PATH': '/usr/bin'})\n"
        "    assert done.stdout == 'one\\n', done.stderr\n"),
    "tests/unit/test_alone.py": (
        "import subprocess, sys\n\n\ndef test_it():\n"
        "    assert subprocess.run([sys.executable, '-I', '-c', 'pass']).returncode == 0\n"),
    # The same one level below, and in place of a copy of the test's own process.
    "tests/unit/test_below.py": (
        "import subprocess, sys\n\nBELOW = \"import subprocess, sys; subprocess.run([sys.executable, '-I', '-c', 'pass'], check=True)\"\n\n\n"
        "def test_it():\n    subprocess.run([sys.executable, '-c', BELOW], check=True)\n"),
    "tests/unit/test_instead.py": (
        "import os, sys\n\n\ndef test_it():\n    child = os.fork()\n    if not child:\n"
        "        os.execv(sys.executable, [sys.executable, '-c', 'pass'])\n    assert os.waitpid(child, 0)[1] == 0\n"),
    # The product starts programs by a function of its own, which it puts in the place of Python's.
    "tests/unit/test_launched.py": (
        "import subprocess, sys\n\n"
        "CHILD = \"import launcher, subprocess, sys; launcher.install(); "
        "subprocess.run([sys.executable, '-c', 'from openprogram import quoted; quoted.quoted()'], check=True)\"\n\n\n"
        "def test_it():\n    subprocess.run([sys.executable, '-c', CHILD], check=True)\n"),
    # Nobody knows what the second test executes.
    "tests/unit/test_skipped.py": (
        "import pytest\n\n\ndef test_it():\n    pass\n\n\ndef test_other():\n    pytest.skip('not here')\n"),
}


def _git(root: Path, *arguments: str) -> None:
    identity = [part for key in ("user.name", "user.email") for part in ("-c", f"{key}=test")]
    subprocess.run(["git", *identity, *arguments], cwd=root, check=True, capture_output=True,
                   env={**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull})


@pytest.fixture(scope="module")
def recorded(tmp_path_factory) -> Path:
    """A repository whose tests all ran once, in one process."""
    if not hasattr(os, "register_at_fork"):
        pytest.skip("nothing is recorded without fork")
    root = tmp_path_factory.mktemp("recorded") / "repository"
    for name, text in FILES.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text, encoding="utf-8")
    for name in ("record_executed.py", "in_child/sitecustomize.py"):
        (root / "scripts/testing" / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "scripts/testing" / name, root / "scripts/testing" / name)
    text = (ROOT / "openprogram/host/_platform/process_launcher.py").read_text(encoding="utf-8")
    (root / "launcher.py").write_text(text.replace("from .lean_imports", "from lean_imports"), encoding="utf-8")
    shutil.copy2(ROOT / "openprogram/host/_platform/lean_imports.py", root / "lean_imports.py")
    _git(root, "init", "--quiet", "-b", "dev")
    _git(root, "add", ".")
    _git(root, "commit", "--quiet", "-m", "First")
    folder = root.parent / "executed"
    folder.mkdir()
    environment = {name: value for name, value in os.environ.items() if not name.startswith(("PYTEST", "OPENPROGRAM", "PYTHON"))}
    done = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:xdist",
                           "-p", "scripts.testing.record_executed", "tests"], cwd=root, capture_output=True, text=True,
                          env={**environment, "OPENPROGRAM_TEST_EXECUTED": str(folder)})
    assert done.returncode == 0, done.stdout + done.stderr
    assert executed_code.keep(folder, root, root / ".git/openprogram-gate/executed.sqlite") == 18
    return root


def _chosen(root: Path, changes: dict[str, tuple[str, str] | None]) -> set[str]:
    before = {name: (root / name).read_text() if (root / name).exists() else None for name in changes}
    try:
        for name, change in changes.items():
            if change is None:
                (root / name).unlink()
            else:
                old, new = change
                assert old in (before[name] or "")
                (root / name).write_text((before[name] or "").replace(old, new, 1) if old else new)
        files = affected_tests.repository_files(root)
        graphs = affected_tests.Graphs.of(root, files)
        wider = affected_tests.select(list(changes), root, files, graphs)
        chosen = affected_tests.by_execution(wider, list(changes), "HEAD", root, files, graphs)
        return {test.rpartition("/")[2][5:-3] for test in chosen.python_tests}
    finally:
        for name, text in before.items():
            if text is None:
                (root / name).unlink(missing_ok=True)
            else:
                (root / name).write_text(text)


PARTS = "openprogram/parts.py"


@pytest.mark.parametrize(("changes", "chosen"), [
    pytest.param({PARTS: ("'many'", "'more'")}, {"many"}, id="one branch of a function"),
    pytest.param({PARTS: ("    result = 'one'\n", "    result = 'one'\n    result += ''\n")}, {"one", "program"}, id="an inserted statement"),
    pytest.param({PARTS: ("def choose(value):\n", "def choose(value):\n    # how many\n")}, set(), id="a comment"),
    pytest.param({PARTS: ("def choose(value)", "def choose(value, more=1)")}, {"one", "many", "program"}, id="a signature"),
    pytest.param({"openprogram/limits.py": ("SMALL = 1", "SMALL = 2")}, {"capped"}, id="a constant, through others made from it"),
    pytest.param({"openprogram/limits.py": ("UNUSED = 5", "UNUSED = 6")}, set(), id="a constant no test uses"),
    pytest.param({PARTS: ("return json.loads(", "return dict(), json.loads(")},
                 {"table_a", "table_b"}, id="what a kept result was made by"),
    pytest.param({"openprogram/table.json": ("1", "2")}, {"table_a", "table_b"}, id="a data file"),
    pytest.param({PARTS: ("function.mark = True", "function.mark = False")}, {"plugin"}, id="a decorator, which runs at the import"),
    pytest.param({PARTS: ("return [1]\n\n\n_KNOWN", "return [2]\n\n\n_KNOWN")}, {"known_a", "known_b"},
                 id="what a kept table was filled by"),
    pytest.param({PARTS: ("def cases():\n    return [1]", "def cases():\n    return [2]")}, {"cases"},
                 id="what the cases of a test are made by"),
    pytest.param({"openprogram/quoted.py": ("'quoted'", "'cited'")}, {"text_a", "text_b", "launched"}, id="a source that tests read"),
    pytest.param({PARTS: ("sides = 4", "sides = 5")}, {"square"}, id="an attribute of a class"),
    pytest.param({PARTS: ("    def count(self):", "    def corners(self):\n        return 0\n\n    def count(self):")}, set(),
                 id="a new method nothing uses"),
    pytest.param({PARTS: ("    return min(value, MOST)\n", "    return least(value)\n\n\ndef least(value):\n    return min(value, MOST)\n")},
                 {"capped"}, id="a new function, through the one that calls it"),
])
def test_a_change_selects_the_tests_that_executed_it(recorded: Path, changes, chosen: set[str]) -> None:
    assert _chosen(recorded, changes) == chosen


def test_without_a_usable_record_the_imports_decide(recorded: Path) -> None:
    """A process that did not record, and a test that is not the one that was recorded."""
    store = recorded / ".git/openprogram-gate/executed.sqlite"
    changed = ["openprogram/table.json"]
    reached = executed_code.reached_by(changed, recorded, "HEAD", [f"tests/unit/test_{name}.py" for name in (
        "alone", "below", "instead", "skipped", "launched", "program", "one")], {}, store)
    assert reached is not None and reached.recorded == {
        "tests/unit/test_launched.py", "tests/unit/test_program.py", "tests/unit/test_one.py"}
    test = recorded / "tests/unit/test_square.py"
    before = test.read_text()
    test.write_text(before + "\n")
    try:
        _git(recorded, "commit", "--quiet", "-am", "Another text")
        assert _chosen(recorded, {PARTS: ("'many'", "'more'")}) == {"many", "square"}
    finally:
        _git(recorded, "reset", "--quiet", "--hard", "HEAD~1")


def test_a_function_that_everything_executes_adds_a_few_tests() -> None:
    """All that imports lead to stay; of the others the ones that execute least beside it make up the number."""
    reached = executed_code.Reached(
        tests=dict.fromkeys("abcdef", "executed it"), parts={"it": set("abcdef")}, size=dict(zip("abcdef", (9, 8, 7, 6, 5, 4))))
    assert executed_code.most_focused(reached, "ab", 3) == {"f"}
    assert executed_code.most_focused(reached, "abcd", 3) == set()
    assert executed_code.most_focused(reached, "", 2) == {"e", "f"}


def test_a_store_that_is_none_is_replaced(recorded: Path, tmp_path: Path) -> None:
    folder, store = tmp_path / "executed", tmp_path / "executed.sqlite"
    shutil.copytree(recorded.parent / "executed", folder)
    store.write_bytes(b"no database " * 100)
    assert executed_code.reached_by([], recorded, "HEAD", [], {}, store) is None
    assert executed_code.keep(folder, recorded, store) == 18
    # A temporary folder is emptied by names relative to it, which are no files of the repository.
    names = [name for name, in executed_code._connect(store).execute("select name from path")]
    assert names and all((recorded / name).exists() for name in names)


def test_a_failed_run_does_not_replace_a_record(recorded: Path, tmp_path: Path) -> None:
    folder = tmp_path / "executed"
    folder.mkdir()
    (folder / "outcomes.json").write_text('{"tests/unit/test_one.py": {"tests": 1, "failed": 1}}')
    assert executed_code.keep(folder, recorded, tmp_path / "executed.sqlite") == 0


def test_a_new_handler_concerns_the_whole_function() -> None:
    before = "def f():\n    try:\n        a()\n        b()\n    finally:\n        c()\n"
    after = before.replace("    finally:", "    except ValueError:\n        d()\n    finally:")
    assert difference(Source(before), Source(after)).units == {"f": None}
    # A name that becomes local to a function changes every statement that reads it.
    assert difference(Source("def f(x):\n    if x:\n        g()\n    return g\n"),
                      Source("def f(x):\n    if x:\n        g = 1\n    return g\n")).units == {"f": None}


def test_old_records_matching_one_name_share_the_supplement(recorded: Path, tmp_path: Path) -> None:
    """Two formerly unrelated helpers now mention the same name. Keep both for proof invalidation."""
    root = tmp_path / "repository"
    shutil.copytree(recorded, root)
    for path, token in ((PARTS, "def choose(value):"), ("openprogram/plugin.py", "def run():")):
        file = root / path
        text = file.read_text(encoding="utf-8")
        file.write_text(text.replace(token, token + "\n    UNUSED = 0"), encoding="utf-8")
    _git(root, "commit", "--quiet", "-am", "Two helpers changed since recording")
    changed = "openprogram/limits.py"
    (root / changed).write_text(FILES[changed].replace("UNUSED = 5", "UNUSED = 9"), encoding="utf-8")
    tests = {"tests/unit/test_many.py", "tests/unit/test_plugin.py"}
    reached = executed_code.reached_by([changed], root, "HEAD", tests, {},
                                       store=root / ".git/openprogram-gate/executed.sqlite")
    assert reached is not None and set(reached.tests) == tests
    assert len(executed_code.most_focused(reached, (), 1)) == 1
    assert executed_code.most_focused(reached, (), float("inf")) == tests


def test_estimate_shows_missing_history_and_slowest_file() -> None:
    estimate = affected_tests._python_estimate
    assert "unavailable" in estimate({"a"}, {}, (1, 4))
    assert "12-15 s for 2/3" in estimate({"a", "b", "c"}, {"a": 12, "b": 3}, (1, 4))
    assert "12 s for 2/2" in estimate({"a", "b"}, {"a": 12, "b": 3}, (3, 3))


def test_member_search_batches_whole_words_without_conflating_paths_or_substrings(tmp_path, monkeypatch):
    _git(tmp_path, "init", "--quiet", "-b", "dev")
    for path, source in {
        "tests/unit/a b.py": "first.first(); first.second(); third_word = 2",
        "scripts/other.py": "first_second, second, counter = 1, 2, 3",
        "openprogram/folder/模块.py": "first = second = 1",
        "docs/other.py": "first()",
    }.items():
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source, encoding="utf-8")
    _git(tmp_path, "add", ".")
    original = subprocess.run
    calls = []

    def run(*args, **kwargs):
        calls.append(args[0])
        return original(*args, **kwargs)

    monkeypatch.setattr(executed_code.subprocess, "run", run)
    assert executed_code._member_files(tmp_path, {"first", "second", "third", "count"}) == {
        "first": {"tests/unit/a b.py", "openprogram/folder/模块.py"},
        "second": {"tests/unit/a b.py", "openprogram/folder/模块.py", "scripts/other.py"},
        "third": set(), "count": set(),
    }
    assert len(calls) == 1
    assert executed_code._member_files(tmp_path, set()) == {}
    assert len(calls) == 1


def test_interrupted_child_report_keeps_records_beyond_a_gap(tmp_path):
    (tmp_path / "child-1").write_bytes(b"first\tfile\nstarted\n" + bytes(5) + b"\nother\n" + bytes(100))
    (tmp_path / "child-2").write_bytes(b"more\tfile\nstarted\n" + bytes(400))
    seen = executed_code._collected(tmp_path)[("test", "file")]
    assert (seen.reported, seen.started, seen.others) == (1, 2, 1)


def test_the_cold_import_scan_matches_serial_including_syntax_errors(tmp_path, monkeypatch):
    from scripts.testing import source_facts

    root = tmp_path / "repo"
    root.mkdir()
    paths = [f"part_{index}.py" for index in range(270)]
    for index, path in enumerate(paths):
        text = "def (" if index % 40 == 0 else f"import part_{index + 1}\npath = 'scripts/{index}.py'\n"
        (root / path).write_text(text, encoding="utf-8")
    monkeypatch.setattr(source_facts, "_known", {})
    monkeypatch.setattr(source_facts, "_store", lambda: tmp_path / "serial")
    expected = source_facts.facts_of(root, paths)
    assert len(expected) == 263
    source_facts._known.clear()
    monkeypatch.setattr(source_facts, "_store", lambda: tmp_path / "parallel")
    assert source_facts.facts_of(root, paths, workers=2) == expected
