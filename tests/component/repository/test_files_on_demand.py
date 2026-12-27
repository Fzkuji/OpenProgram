"""Processes of a run import the files they run (``tests/support/files_on_demand.py``)."""
from __future__ import annotations

from collections import Counter
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from tests.support.files_on_demand import Files

ROOT = Path(__file__).resolve().parents[3]


def test_the_repository_hook_activates_on_demand_collection_on_both_sides(pytestconfig):
    """The synthetic projects below load the scheduler directly. Check the real hook too."""
    root = pytestconfig.pluginmanager.get_plugin(str(ROOT / "tests/conftest.py"))
    assert root is not None
    name = "openprogram-files-on-demand"
    manager = pytest.PytestPluginManager()
    manager.register(object(), "xdist")
    config = SimpleNamespace(
        pluginmanager=manager, args=[__file__], invocation_params=SimpleNamespace(dir=ROOT),
        option=SimpleNamespace(dist="worksteal", tx=["popen"], collectonly=False),
        getoption=lambda _key, default: default,
    )
    root.pytest_configure(config)
    controller = manager.get_plugin(name)
    assert controller is not None
    worker = SimpleNamespace(workerinput={}, option=SimpleNamespace(), pluginmanager=pytest.PytestPluginManager())
    controller.pytest_configure_node(worker)
    root.pytest_configure(worker)
    assert worker.pluginmanager.hasplugin(name)


CONFTEST = f"""
import os, sys, time
sys.path.insert(0, {str(ROOT)!r})
from tests.support.files_on_demand import pytest_configure

def note(what):
    with open("log", "a") as log:
        log.write(f"{{os.getpid()}} {{what}}\\n")
"""
HEAD = "import os, time\nimport pytest\nfrom conftest import note\nnote('import ' + os.path.basename(__file__))\n"
MODULE = "@pytest.fixture(scope='module', autouse=True)\ndef around():\n    yield\n    note('end ' + os.path.basename(__file__))\n"


def _environment() -> dict[str, str]:
    """Without what this run tells its own processes."""
    return {name: value for name, value in os.environ.items() if not name.startswith(("PYTEST", "OPENPROGRAM_TEST", "PYTHONPATH"))}


def _run(folder: Path, files: dict[str, str], *options: str, conftest: str = "") -> tuple[subprocess.CompletedProcess, list[list[str]]]:
    (folder / "conftest.py").write_text(CONFTEST + conftest)
    (folder / "pytest.ini").write_text("[pytest]\nmarkers =\n    slow: left out\n")
    for name, body in files.items():
        (folder / name).write_text(HEAD + MODULE + body)
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--dist", "worksteal",
                           "-m", "not slow", *options, *files], cwd=folder, env=_environment(), capture_output=True, text=True, timeout=90)
    log = folder / "log"
    return done, [line.split() for line in log.read_text().splitlines()] if log.exists() else []


def _tests(count: int, body: str = "pass") -> str:
    return f"@pytest.mark.parametrize('i', range({count}))\ndef test_it(i):\n    note(f'ran {{__name__}}[{{i}}]')\n    {body}\n"


def test_a_file_is_imported_where_it_runs_and_what_goes_wrong_is_named(tmp_path):
    files = {f"test_plain_{number}.py": _tests(3) for number in range(8)} | {
        "test_ends.py": _tests(9, "os._exit(3) if i == 4 else None"),
        "test_missing.py": "import nothing_of_this_name\n" + _tests(1),
        "test_ends_import.py": "os._exit(4)\n" + _tests(1),
        "test_fails.py": _tests(2, "assert [i] == [0]") + "@pytest.mark.slow\ndef test_slow():\n    assert 0\n",
        "test_none.py": "@pytest.mark.slow\ndef test_slow():\n    assert 0\n",
    }
    done, log = _run(tmp_path, files, "-n", "2", "--max-worker-restart", "5")
    text = done.stdout + done.stderr

    assert done.returncode == 1, text
    summary = {line.split(" - ")[0] for line in text.splitlines() if line.startswith(("FAILED ", "ERROR "))}
    assert summary == {"FAILED test_ends.py::test_it[4]", "FAILED test_ends_import.py", "FAILED test_fails.py::test_it[1]",
                       "ERROR test_missing.py"}, text
    assert "crashed while running 'test_ends.py::test_it[4]'" in text and "crashed while running 'test_ends_import.py'" in text
    assert "No module named 'nothing_of_this_name'" in text and "assert [1] == [0]" in text
    assert "3 failed, 33 passed, 1 error" in text  # 8 * 3, the other 8 and the other 1

    ran = Counter(name for _process, what, name in log if what == "ran")
    assert set(ran.values()) == {1} and len(ran) == 8 * 3 + 9 + 2
    where = {(process, name.partition("[")[0] + ".py") for process, what, name in log if what == "ran"}
    imported = [(process, name) for process, what, name in log if what == "import"]
    left = {"test_missing.py", "test_ends_import.py", "test_none.py"}
    assert {one for one in imported if one[1] not in left} == where
    names = Counter(name for _process, name in imported)
    assert all(names[f"test_plain_{number}.py"] <= 2 for number in range(8)) and names["test_none.py"] == 1
    assert sum(names.values()) < len(files) + 6  # and not 2 * len(files): only tests that were taken over import again

    # What a file set up for itself ends before the next one is imported.
    for process in {process for process, _what, _name in log}:
        open_file = ""
        for _process, what, name in (one for one in log if one[0] == process):
            if what == "import":
                assert not open_file
            open_file = {"ran": name.partition("[")[0] + ".py", "end": ""}.get(what, open_file)


def test_a_process_without_work_takes_over_tests_of_a_long_file(tmp_path):
    done, log = _run(tmp_path, {"test_long.py": _tests(10, "time.sleep(0.2)")}, "-n", "2")
    assert "10 passed" in done.stdout, done.stdout + done.stderr
    ran = [(process, name) for process, what, name in log if what == "ran"]
    assert len({name for _process, name in ran}) == len(ran) == 10
    assert len({process for process, _name in ran}) == 2


def test_other_tests_in_another_process_are_an_error(tmp_path):
    differs = ("@pytest.mark.parametrize('i', [f'{os.getpid()}-{n}' for n in range(10)])\n"
               "def test_it(i):\n    time.sleep(0.2)\n")
    done, _log = _run(tmp_path, {"test_differs.py": differs}, "-n", "2")
    assert done.returncode == 1 and "ERROR test_differs.py" in done.stdout, done.stdout + done.stderr
    assert "other tests in one process than in another" in done.stdout


def test_the_fixtures_of_the_session_last_for_all_files_and_their_failure_is_reported(tmp_path):
    test = "def test_it(whole):\n    note('ran it')\n"
    session = ("import pytest\n@pytest.fixture(scope='session')\ndef whole():\n    note('session begins')\n    yield\n"
               "    note('session ends')\n    raise RuntimeError('it broke')\n")
    done, log = _run(tmp_path, {"test_first.py": test, "test_second.py": test}, "-n", "1", conftest=session)
    assert [what for _process, what, name in log if what == "session"] == ["session", "session"]
    assert done.returncode == 1 and "ERROR test_second.py::test_it - RuntimeError: it broke" in done.stdout, done.stdout


def test_no_test_at_all_is_reported_as_such(tmp_path):
    only_slow = "@pytest.mark.slow\ndef test_slow():\n    pass\n"
    done, _log = _run(tmp_path, {"test_a.py": only_slow, "test_b.py": only_slow}, "-n", "2")
    assert done.returncode == 5, done.stdout + done.stderr


class _Node:
    shutting_down = False

    def __init__(self) -> None:
        self.told: list = []
        self.asked: list = []
        self.gone = False

    def sendcommand(self, _name: str, indices: list) -> None:
        if self.gone:
            raise OSError("closed")
        self.told += indices

    def send_steal(self, indices: list) -> None:
        self.asked.append(indices)


def _files(*files: str) -> Files:
    session = SimpleNamespace(testscollected=0)
    return Files(SimpleNamespace(rootpath=Path("/r"), invocation_params=SimpleNamespace(dir=Path("/r")), session=session,
                                 pluginmanager=SimpleNamespace(getplugin=lambda _name: session)), list(files))


def test_files_go_out_in_the_order_given_and_a_dead_process_gets_none():
    files, dead, alive = _files("a.py", "b.py"), _Node(), _Node()
    dead.gone = True
    files.add_node(dead)
    files.add_node(alive)
    assert alive.told == [("a.py", ())] and not dead.told
    files.add_node_collection(alive, ["a.py::x"])
    assert files.config.session.testscollected == 2  # the other file is taken to have as many
    files.mark_test_complete(alive, 0)
    assert alive.told == [("a.py", ()), ("b.py", ())]
    assert files.remove_node(dead) is None and not files.tests_finished
    files.add_node_collection(alive, [])
    assert files.tests_finished and files.config.session.testscollected == 1


def test_half_of_what_is_left_changes_hands_and_none_is_lost_with_a_process():
    files, busy, idle = _files("a.py"), _Node(), _Node()
    files.add_node(busy)
    files.add_node(idle)
    assert not busy.asked  # nobody knows yet what the file holds
    files.add_node_collection(busy, [f"a.py::{number}" for number in range(8)])
    assert busy.asked == [[4, 5, 6, 7]]
    files.mark_test_complete(busy, 0)
    assert len(busy.asked) == 1 and not files.tests_finished  # one request at a time
    files.remove_pending_tests_from_node(busy, [4, 5, 6, 7])
    given = ("a.py", ("a.py::4", "a.py::5", "a.py::6", "a.py::7"))
    assert idle.told == [given]

    # It ends while it imports the file, and the other one in its second test.
    assert files.remove_node(idle) == "a.py"
    assert files.remove_node(busy) == "a.py::1"
    fresh = _Node()
    files.add_node(fresh)
    assert fresh.told == [("a.py", ("a.py::2", "a.py::3"))]
    files.add_node_collection(fresh, ["a.py::2", "a.py::3"])
    files.mark_test_complete(fresh, 0)
    files.mark_test_complete(fresh, 1)
    assert files.tests_finished


@pytest.mark.skipif(not hasattr(os, "register_at_fork"), reason="nothing is recorded without fork")
def test_what_an_import_between_two_files_executes_belongs_to_neither(tmp_path):
    from scripts.testing.executed_code import _collected

    (tmp_path / "scripts/testing").mkdir(parents=True)
    text = (ROOT / "scripts/testing/record_executed.py").read_text(encoding="utf-8")
    (tmp_path / "scripts/testing/record_executed.py").write_text(text, encoding="utf-8")
    (tmp_path / "product.py").write_text("def cases():\n    return [1]\n\n\ndef used():\n    return 1\n")
    (tmp_path / "executed").mkdir()
    files = {"test_first.py": "import product\ndef test_it():\n    assert product.used()\n",
             "test_second.py": "import product\ndef pytest_generate_tests(metafunc):\n    metafunc.parametrize('one', product.cases())\n"
                               "def test_it(one):\n    assert one\n"}
    for name, body in files.items():
        (tmp_path / name).write_text(body)
    (tmp_path / "conftest.py").write_text(CONFTEST)
    done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "scripts.testing.record_executed",
                           "-n", "1", "--dist", "worksteal", *files], cwd=tmp_path, capture_output=True, text=True, timeout=90,
                          env={**_environment(), "OPENPROGRAM_TEST_EXECUTED": str(tmp_path / "executed")})
    assert "2 passed" in done.stdout, done.stdout + done.stderr
    seen = _collected(tmp_path / "executed")
    assert seen["test", "test_first.py"].paths["product.py"] == {6}
    assert "product.py" not in seen["test", "test_second.py"].paths and seen["test", ""].paths["product.py"] == {2}
