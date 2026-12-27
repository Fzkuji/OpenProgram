"""scripts/checks/async_blocking.py: blocking calls in async def, held by a baseline."""
from __future__ import annotations

import json
from pathlib import Path
import time

from scripts.checks import async_blocking as check


def _names(source: str) -> list[str]:
    return [name for _line, name in check.hits(source)]


def test_blocking_calls_directly_in_async_def_are_found_through_import_aliases() -> None:
    source = """
import time, subprocess as sp
import urllib.request
from requests import get as fetch
from os import system

async def route():
    time.sleep(1)
    sp.run(["git", "status"])
    fetch("https://example.invalid")
    urllib.request.urlopen("https://example.invalid")
    system("true")
"""
    assert _names(source) == ["time.sleep", "subprocess.run", "requests.get",
                              "urllib.request.urlopen", "os.system"]


def test_handed_off_work_sync_functions_and_lookalikes_are_not_reported() -> None:
    source = """
import asyncio, time, subprocess

def sync_helper():
    time.sleep(1)

async def route(requests):
    await asyncio.sleep(1)
    await asyncio.to_thread(time.sleep, 1)
    await asyncio.to_thread(lambda: subprocess.run(["x"]))
    def worker():
        subprocess.check_output(["x"])
    requests.get("not the requests module")
    await asyncio.create_subprocess_exec("x")
"""
    assert _names(source) == []


def test_an_allow_comment_with_a_reason_exempts_the_call() -> None:
    source = """
import time

async def shutdown():
    # blocking-ok: a bounded 50 ms wait while the process exits
    time.sleep(0.05)
    time.sleep(0.05)  # blocking-ok: same
    time.sleep(1)  # blocking-ok:
"""
    assert check.hits(source) == [(8, "time.sleep")]


def test_nested_async_def_is_checked_on_its_own() -> None:
    source = """
import time
def outer():
    async def inner():
        time.sleep(1)
    return inner
"""
    assert _names(source) == ["time.sleep"]


def test_counts_rise_fail_and_falls_are_lowered_never_raised() -> None:
    baseline = {"openprogram/a.py": {"time.sleep": 2}, "openprogram/b.py": {"os.system": 1}}
    counts = {"openprogram/a.py": {"time.sleep": 1, "subprocess.run": 1}}
    raised, lowered = check.compare(counts, baseline, ["openprogram/a.py", "openprogram/b.py"])
    assert raised == [("openprogram/a.py", "subprocess.run", 1, 0)]
    assert lowered == [("openprogram/a.py", "time.sleep", 1, 2), ("openprogram/b.py", "os.system", 0, 1)]
    assert check.lower(baseline, counts, ["openprogram/a.py"]) == {
        "openprogram/a.py": {"time.sleep": 1}, "openprogram/b.py": {"os.system": 1}}


def test_raises_lists_entries_that_grew_or_appeared() -> None:
    before = {"openprogram/a.py": {"time.sleep": 1}}
    after = {"openprogram/a.py": {"time.sleep": 2}, "openprogram/c.py": {"input": 1}}
    assert check.raises(before, after) == [("openprogram/a.py", "time.sleep", 1, 2),
                                           ("openprogram/c.py", "input", 0, 1)]
    assert check.raises(after, before) == []


def test_main_fails_on_a_new_hit_in_a_changed_file(tmp_path: Path, monkeypatch, capsys) -> None:
    package = tmp_path / "openprogram"
    package.mkdir()
    (package / "route.py").write_text("import time\nasync def r():\n    time.sleep(1)\n", encoding="utf-8")
    baseline = tmp_path / "baseline.json"
    baseline.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    monkeypatch.setattr(check, "BASELINE", baseline)
    monkeypatch.chdir(tmp_path)
    assert check.main(["openprogram/route.py"]) == 1
    assert "openprogram/route.py:3 time.sleep" in capsys.readouterr().err

    baseline.write_text(json.dumps({"openprogram/route.py": {"time.sleep": 2}}), encoding="utf-8")
    assert check.main(["openprogram/route.py", "--lower"]) == 0
    assert json.loads(baseline.read_text(encoding="utf-8")) == {"openprogram/route.py": {"time.sleep": 1}}


def test_the_recorded_baseline_holds_only_files_in_the_package() -> None:
    recorded = json.loads(check.BASELINE.read_text(encoding="utf-8"))
    assert all(check.in_package(path) for path in recorded)
    assert all(name in check.BLOCKING or name.lstrip(".") in check.METHODS
               or name.startswith((check.STORE, check.IMPORT)) for calls in recorded.values() for name in calls)


def test_a_file_or_database_used_in_a_coroutine_is_found() -> None:
    source = """
import asyncio, os, sqlite3

async def route(path, connection, library):
    open(path)
    os.listdir(path)
    path.read_text()
    sqlite3.connect(path)
    connection.execute("SELECT 1")
    await library.execute("SELECT 1")
    await asyncio.to_thread(path.read_text)
    os.path.exists(path)
"""
    assert _names(source) == ["open", "os.listdir", ".read_text", "sqlite3.connect", ".execute"]


def test_a_store_is_found_by_the_name_of_what_returns_it() -> None:
    source = """
async def route(session_id):
    default_db().get_session(session_id)
    store = get_trace_store()
    store.list_traces()
    await store.list_traces_async()
    await asyncio.to_thread(store.list_traces)
    await asyncio.to_thread(lambda: get_trace_store().list_traces())
    get_prompt_rollout_manager().set_rollout()
    get_metrics_registry().count()

def in_a_thread():
    default_db().get_session("s")
"""
    assert sorted(check.hits(source)) == [
        (3, "store default_db"), (3, "store default_db.get_session"),
        (4, "store get_trace_store"), (5, "store get_trace_store.list_traces"),
        (9, "store get_prompt_rollout_manager"), (9, "store get_prompt_rollout_manager.set_rollout")]


def test_an_import_counts_when_the_start_does_not_load_the_module() -> None:
    source = """
async def route():
    import json
    from openprogram.loaded import a
    from openprogram.late import b
    from .late import c
    import websockets.frames
"""
    started = frozenset({"openprogram.loaded"})
    assert check.hits(source, "openprogram/pkg/route.py", started) == [
        (5, "import openprogram.late"), (6, "import openprogram.pkg.late"), (7, "import websockets.frames")]
    assert check.hits(source, "openprogram/pkg/route.py") == []


def test_the_modules_of_the_start_are_read_from_the_import_statements(tmp_path: Path) -> None:
    def write(path: str, text: str = "") -> None:
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")

    for package in ("openprogram", "openprogram/interfaces", "openprogram/interfaces/server", "openprogram/a"):
        write(f"{package}/__init__.py")
    write("openprogram/interfaces/server/server.py", """
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    import openprogram.for_types
try:
    from openprogram.a import first
except ImportError:
    pass
def create_app():
    from ... import routes
def later():
    import openprogram.later
""")
    write("openprogram/a/first.py", "from . import second\nimport httpx\n")
    for name in ("a/second", "routes", "later", "for_types"):
        write(f"openprogram/{name}.py")
    started = check.startup_modules(tmp_path)
    assert {"openprogram.a.first", "openprogram.a.second", "openprogram.routes", "httpx"} <= started
    assert not {"openprogram.later", "openprogram.for_types"} & started


def test_cached_checks_follow_startup_changes_and_recheck_unchanged_coroutines(tmp_path, monkeypatch):
    import os

    from scripts.testing import file_facts

    monkeypatch.setattr(file_facts, "cache_folder", lambda: tmp_path / "cache")
    startup = tmp_path / "openprogram/interfaces/server/server.py"
    startup.parent.mkdir(parents=True)
    startup.write_text("import httpx\n", encoding="utf-8")
    route = "openprogram/route.py"
    source = "async def route():\n    import httpx\n    open('a')\n"
    (tmp_path / route).write_text(source, encoding="utf-8")
    before, detail = check.counts_for([route], tmp_path)
    assert before == {route: {"open": 1}} and detail[route] == [(3, "open")]
    stamp = startup.stat()
    startup.write_text("import anyio\n", encoding="utf-8")
    os.utime(startup, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    parse, parsed = check.ast.parse, []
    monkeypatch.setattr(check.ast, "parse", lambda text, **kw: parsed.append(text) or parse(text, **kw))
    after, detail = check.counts_for([route], tmp_path)
    assert parsed == ["import anyio\n"]
    assert after == {route: {"import httpx": 1, "open": 1}}
    assert detail[route] == [(2, "import httpx"), (3, "open")]
    assert check.counts_for([route], tmp_path, partial=True) == (after, detail)
    (tmp_path / route).write_text(source.replace("open('a')", "pass"), encoding="utf-8")
    assert check.counts_for([route], tmp_path)[0] == {route: {"import httpx": 1}}
    startup.unlink()
    (tmp_path / route).unlink()
    assert check.counts_for([route], tmp_path) == ({}, {})


def test_the_start_of_the_worker_loads_its_routes_and_not_the_mcp_sdk() -> None:
    started = check.startup_modules()
    assert {"fastapi", "openprogram.interfaces.server.owner_auth",
            "openprogram.interfaces.server.routes.catalog.mcp"} <= started
    assert "openprogram.extensions.mcp.client" not in started


def test_every_file_is_within_the_baseline_and_quickly_read() -> None:
    """20 s of processor time is the limit, and 7 s is usual."""
    before = time.process_time()
    baseline = json.loads(check.BASELINE.read_text(encoding="utf-8"))
    scope = {*check.package_files(), *baseline}
    counts, _detail = check.counts_for(scope)
    assert time.process_time() - before < 20
    raised, _lowered = check.compare(counts, baseline, scope)
    assert raised == []
