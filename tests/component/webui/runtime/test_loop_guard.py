"""tests/support/loop_guard.py: a wait of the server's coroutines is found also inside helper functions."""
from __future__ import annotations

import ast
import asyncio
import sqlite3
import subprocess
import sys
import threading

import pytest

from scripts.checks import async_blocking
from tests.support import loop_guard

_ROUTE = "openprogram/interfaces/server/routes/made_up.py"
_TURN = "openprogram/runtime/made_up.py"
_BODY = "openprogram.interfaces.server.ws_protocol"


def _module(source: str, path: str = _ROUTE) -> dict:
    """``source`` as if it were a file of the package."""
    names: dict = {}
    exec(compile(source, str(loop_guard.ROOT / path), "exec"), names)
    return names


def _reached(coroutine) -> list[tuple[str, str]]:
    with loop_guard.watching() as reached:
        asyncio.run(coroutine)
    return [(path, name) for path, name, _site in loop_guard.waits(reached)]


_DEEP = """
def read(path):
    return open(path).read()

def helper(path):
    return read(path)

async def handler(path):
    return helper(path)
"""


def test_a_file_opened_two_functions_deep_is_found(tmp_path):
    file = tmp_path / "a"
    file.write_text("x", encoding="utf-8")
    route = _module(_DEEP)
    with loop_guard.watching() as reached:
        asyncio.run(route["handler"](file))
    [(path, name, site)] = loop_guard.waits(reached)
    assert (path, name) == (_ROUTE, "handler file")
    assert site == f"{_ROUTE}:3 read [{str(file)[:120]}]"
    assert loop_guard.waits(reached, {_ROUTE: {"handler file": 1}}) == []


def test_folders_databases_statements_and_first_imports_are_found(tmp_path, monkeypatch):
    (tmp_path / "made_up_module.py").write_text("import os\nos.listdir('.')\n", encoding="utf-8")
    kept = sqlite3.connect(tmp_path / "before.db")
    route = _module("""
import os, sqlite3
async def folder(path): return os.listdir(path)
async def database(path): sqlite3.connect(path).close()
async def statement(connection): connection.execute("SELECT 1")
async def first_import():
    import made_up_module
async def by_name():
    import importlib
    importlib.import_module("made_up_module")
async def of_the_start():
    import openprogram.interfaces.server.owner_auth
async def body():
    import openprogram.interfaces.server.ws_protocol
""")
    sys.path.insert(0, str(tmp_path))
    try:
        assert _reached(route["folder"](tmp_path)) == [(_ROUTE, "folder folder")]
        assert _reached(route["database"](tmp_path / "a.db")) == [(_ROUTE, "database database")]
        with loop_guard.watching():
            connection = sqlite3.connect(tmp_path / "b.db")
        assert _reached(route["statement"](connection)) == [(_ROUTE, "statement database")]
        # The second time it is loaded: the answer may not depend on the tests that ran before.
        for _ in range(2):
            assert _reached(route["first_import"]()) == [(_ROUTE, "first_import import")]
        assert _reached(route["by_name"]()) == [(_ROUTE, "by_name import")]
        assert _reached(route["of_the_start"]()) == []
        # Nor does what its body loads, when a test asks for it first.
        import openprogram.interfaces.server as package
        from openprogram.interfaces.server import ws_protocol
        monkeypatch.setattr(package, "ws_protocol", ws_protocol)  # both are put back afterwards
        monkeypatch.delitem(sys.modules, _BODY)
        monkeypatch.setattr(loop_guard, "_started", frozenset({"openprogram", _BODY}))
        assert _reached(route["body"]()) == []
    finally:
        sys.path.remove(str(tmp_path))
        sys.modules.pop("made_up_module", None)
        connection.close()
        kept.close()


def test_threads_tests_and_the_loop_of_a_turn_are_not_reported(tmp_path):
    file = tmp_path / "a"
    file.write_text("x", encoding="utf-8")
    route, turn = _module(_DEEP), _module(_DEEP, _TURN)

    async def in_a_thread():
        await asyncio.to_thread(route["helper"], file)

    async def by_the_test():
        open(file).close()
        route["helper"](file)

    async def of_the_server():
        await turn["handler"](file)

    assert _reached(in_a_thread()) == []
    assert _reached(by_the_test()) == []
    assert _reached(of_the_server()) == []
    # The same coroutine of a turn on the server's own loop is reported.
    called = _module("async def handler(turn, path): await turn(path)")
    assert _reached(called["handler"](turn["handler"], file)) == [(_TURN, "handler file")]


def test_a_callback_of_the_loop_is_found(tmp_path):
    file = tmp_path / "a"
    file.write_text("x", encoding="utf-8")
    route = _module(_DEEP)

    async def later():
        asyncio.get_running_loop().call_soon(route["helper"], file)
        await asyncio.sleep(0)

    assert _reached(later()) == [(_ROUTE, "helper file")]


def test_the_baseline_names_coroutines_that_exist():
    """An entry whose coroutine is gone has to be removed, so the list only shrinks."""
    gone = []
    for path, names in loop_guard.load_baseline().items():
        file = loop_guard.ROOT / path
        defined = {node.name for node in ast.walk(ast.parse(file.read_text(encoding="utf-8")))
                   if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))} if file.is_file() else set()
        gone += [f"{path}: {name}" for name in names
                 if not {part for part in name.rsplit(" ", 1)[0].split(".") if part != "<locals>"} & defined]
        assert all(name.rsplit(" ", 1)[1] in {"file", "folder", "database", "import"} for name in names)
    assert gone == []


@pytest.mark.parametrize("file", ["catalog/mcp.py", "settings/analytics.py", "identity/security.py",
                                  "execution/webhooks.py"])
def test_the_routes_moved_to_threads_have_no_entry(file):
    from scripts.checks import async_blocking

    path = f"openprogram/interfaces/server/routes/{file}"
    assert path not in loop_guard.load_baseline()
    assert path not in async_blocking.load_baseline(async_blocking.BASELINE.read_text(encoding="utf-8"))


def test_the_product_does_not_carry_the_guard():
    def found(pattern: str) -> list[str]:
        return subprocess.run(["git", "grep", "-lE", pattern, "--", "openprogram", "packaging"],
                              cwd=loop_guard.ROOT, capture_output=True, text=True).stdout.split()

    assert found("tests[./]support|LOOP_GUARD") == []
    # In the process kept for the next Program, not the Worker: which files it was made from.
    assert found("addaudithook") == ["openprogram/runtime/conversation/prepared_process.py"]


def test_nested_watches_and_other_threads_do_not_disturb_each_other(tmp_path):
    route = _module(_DEEP)
    with loop_guard.watching() as outer:
        with loop_guard.watching() as inner:
            thread = threading.Thread(target=lambda: asyncio.run(route["handler"](__file__)))
            thread.start()
            thread.join()
    assert loop_guard.waits(inner) and not loop_guard.waits(outer)


def test_the_imports_kept_for_the_next_process_follow_the_files(tmp_path, monkeypatch):
    from scripts.testing import file_facts

    package, cache = tmp_path / "openprogram", tmp_path / "cache"
    monkeypatch.setattr(file_facts, "cache_folder", lambda: cache)
    server = package / "interfaces" / "server"
    server.mkdir(parents=True)
    for folder in (package, server.parent, server):
        (folder / "__init__.py").write_text("", encoding="utf-8")
    (server / "server.py").write_text("import openprogram.first\n", encoding="utf-8")
    (package / "first.py").write_text("import httpx\n", encoding="utf-8")
    parsed, parse, modules = [], async_blocking.ast.parse, async_blocking.startup_modules
    monkeypatch.setattr(async_blocking.ast, "parse", lambda text: parsed.append(text) or parse(text))
    monkeypatch.setattr(async_blocking, "startup_modules", lambda: modules(tmp_path))

    def start():
        monkeypatch.setattr(loop_guard, "_started", None)
        loop_guard._not_at_start({})
        return loop_guard._started

    assert "httpx" in start() and "import httpx\n" in parsed
    parsed.clear()
    assert "httpx" in start() and parsed == []
    (package / "first.py").write_text("import openprogram.second\n", encoding="utf-8")
    (package / "second.py").write_text("import anyio\n", encoding="utf-8")
    loaded = start()
    assert "anyio" in loaded and "httpx" not in loaded
    assert parsed == ["import openprogram.second\n", "import anyio\n"]
    kept, = cache.glob("*.facts")
    kept.write_text("half a fi", encoding="utf-8")
    parsed.clear()
    assert start() == loaded and "import anyio\n" in parsed
