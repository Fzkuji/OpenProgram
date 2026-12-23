"""Threads that need the Programs while another one loads them get them whole.

Each case runs in a process of its own, where nothing has loaded the Programs.
A finder makes one lookup slow, as a cold disk does, so the threads always
meet in the same place.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]

_HARNESS = """
import json, sys, threading, time
from openprogram.host import runtime_facts
from openprogram.runtime import program_host

reached = threading.Event()

class SlowLookup:
    def __init__(self, name): self.name = name
    def find_spec(self, name, path=None, target=None):
        if name == self.name and not reached.is_set():
            reached.set()
            time.sleep(0.3)

results = {}
def in_thread(name, call, after=True):
    def run():
        if after: reached.wait(30)
        try: results[name] = call()
        except BaseException as error: results[name] = repr(error)
    thread = threading.Thread(target=run)
    thread.start()
    return thread

def finish(*threads):
    for thread in threads: thread.join(60)
    from openprogram.programs._host.registry import load_errors
    results["host"] = program_host.loaded()
    results["errors"] = [row for row in load_errors() if "Deadlock" in row["error"]]
    print(json.dumps(results))
"""

_LOADER_AND_DIRECT_IMPORT = _HARNESS + """
sys.meta_path.insert(0, SlowLookup("openprogram.programs"))
def direct():
    import openprogram.programs._host.meta_storage
    return "ok"
def load():
    runtime_facts.load_programs()
    return program_host.loaded()
finish(in_thread("load", load, after=False), in_thread("direct", direct))
"""

_SERVICE_AND_FUNCTION_LIST = _HARNESS + """
from openprogram.interfaces.server import function_catalog
from openprogram.interfaces.server.routes.catalog import applications
sys.meta_path.insert(0, SlowLookup("openprogram.programs"))
finish(in_thread("service", lambda: type(applications._build_service()).__name__, after=False),
       in_thread("functions", lambda: len(function_catalog._discover_functions()) > 0))
"""

_PROFILE_DURING_LOAD = _HARNESS + """
from openprogram.runtime.permissions import tool_profiles
# The Program host is registered by now, the tools are not.
sys.meta_path.insert(0, SlowLookup("openprogram.programs.tools"))
finish(in_thread("load", lambda: runtime_facts.load_programs() is None, after=False),
       in_thread("profile", lambda: tool_profiles.profile("grep") is not None))
"""


def _run(code: str, tmp_path: Path) -> dict:
    env = {**os.environ, "HOME": str(tmp_path), "OPENPROGRAM_DATA_DIR": str(tmp_path / "state")}
    ran = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert ran.returncode == 0, ran.stderr[-2000:]
    assert "did not load" not in ran.stderr
    return json.loads(ran.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("code, expected", [
    pytest.param(_LOADER_AND_DIRECT_IMPORT, {"load": True, "direct": "ok"}, id="load-beside-a-direct-import"),
    pytest.param(_SERVICE_AND_FUNCTION_LIST, {"service": "ApplicationService", "functions": True},
                 id="application-service-beside-the-function-list"),
    pytest.param(_PROFILE_DURING_LOAD, {"load": True, "profile": True}, id="tool-profile-during-the-load"),
])
def test_every_thread_gets_the_whole_layer(tmp_path, code, expected):
    assert _run(code, tmp_path) == {**expected, "host": True, "errors": []}


def test_a_program_whose_import_met_another_is_loaded_again(monkeypatch):
    from openprogram.host import runtime_facts
    from openprogram.programs._host import registry

    passes = []
    monkeypatch.setattr(registry, "_load_errors", [
        {"name": "broken", "error": "ImportError: missing"},
        {"name": "goal", "error": "_DeadlockError: deadlock detected by _ModuleLock('goal')"},
    ])
    monkeypatch.setattr(registry, "rescan", lambda: (passes.append(1), registry._load_errors.pop()))
    runtime_facts.load_programs()
    assert passes == [1]
    # What is left is a real failure, which another pass would not repair.
    runtime_facts.load_programs()
    assert passes == [1] and [row["name"] for row in registry.load_errors()] == ["broken"]


def test_a_real_failure_is_logged_with_its_traceback(monkeypatch, caplog):
    import importlib

    import openprogram

    def broken(name, package=None):
        raise ImportError(f"no {name}")

    monkeypatch.setattr(importlib, "import_module", broken)
    openprogram._load_programs()
    [record] = [r for r in caplog.records if r.message == "Programs did not load"]
    assert record.levelname == "ERROR" and record.exc_info[0] is ImportError
