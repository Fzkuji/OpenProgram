"""Where no sandbox holds the code ``ptc_execute`` runs, everything about it says so."""
from __future__ import annotations

import asyncio
import json
import shutil
import sys
import time
from types import SimpleNamespace

import pytest

from openprogram.host import sandbox
from openprogram.programs.tools.code import ptc_execute as tool
from openprogram.runtime.agent_registry import builtin_agents
from openprogram.runtime.permissions.approvals import approval
from openprogram.runtime.ptc import PTCToolBroker, PTCResult, pool, run_ptc_code


@pytest.fixture(params=["host", "os_sandbox"])
def isolation(request, monkeypatch):
    for module in (sandbox, tool):
        monkeypatch.setattr(module, "code_isolation", lambda: request.param)
    return request.param


@pytest.mark.parametrize("platform, tools, expected", [
    ("win32", ("docker",), "host"), ("linux", ("bwrap",), "os_sandbox"), ("linux", (), "host"),
])
def test_isolation_is_what_this_computer_has(monkeypatch, platform, tools, expected):
    monkeypatch.delenv("OPENPROGRAM_PTC_ISOLATION", raising=False)
    monkeypatch.setattr(sys, "platform", platform)
    monkeypatch.setattr(shutil, "which", lambda name, **_kw: name if name in tools else None)
    assert sandbox.code_isolation() == expected


def test_a_container_counts_only_with_docker(monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_PTC_ISOLATION", "container")
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(shutil, "which", lambda name, **_kw: name)
    assert sandbox.code_isolation() == "container"
    monkeypatch.setattr(shutil, "which", lambda name, **_kw: None)
    assert sandbox.code_isolation() == "host"


def test_the_description_promises_a_sandbox_only_where_there_is_one(isolation):
    from openprogram.programs._host.runtime import current_tool

    said = current_tool(tool.ptc_execute).description
    assert ("has no network and writes only inside" in said) is (isolation == "os_sandbox")
    assert ("runs with the user's own permissions" in said) is (isolation == "host")


@pytest.mark.parametrize("ran_on, reported", [("host", "host"), ("os_sandbox", None)])
def test_the_result_says_that_nothing_held_the_code(monkeypatch, ran_on, reported):
    async def ran(*_args, **_options):
        return PTCResult(True, "", "", 1, 0, 1.0, isolation_mode=ran_on)

    monkeypatch.setattr(tool, "run_ptc_code", ran)
    out = asyncio.run(tool._ptc_execute_impl("return 1", tools_override={}))
    assert json.loads(out.text).get("isolation_mode") == reported


def test_the_approval_card_warns_about_code_nothing_holds(isolation):
    warning = approval._no_sandbox_warning("ptc_execute")
    assert ("all your permissions" in warning) is (isolation == "host")
    assert approval._no_sandbox_warning("bash") == ""


def test_an_agent_without_a_command_tool_runs_code_only_in_a_sandbox(isolation):
    allowed = builtin_agents.builtin_configuration("deep-research")["tools"]["allowed"]
    assert ("ptc_execute" in allowed) is (isolation == "os_sandbox")
    assert "ptc_execute" in builtin_agents.builtin("deep-research")["tools"]["allowed"]


@pytest.mark.parametrize("language", ["en", "zh"])
def test_both_versions_of_that_agent_are_known_as_untouched(isolation, language):
    fingerprint = builtin_agents._fingerprint(builtin_agents._shipped_record("deep-research", language))
    assert builtin_agents._KNOWN_FINGERPRINTS["deep-research"][fingerprint] == language


def _run(code, folder, *, warm, monkeypatch, timeout_s):
    monkeypatch.delenv("OPENPROGRAM_PTC_ISOLATION", raising=False)
    workers = pool.WarmSandboxPool()
    monkeypatch.setattr(pool, "get_warm_ptc_pool", lambda: workers)

    async def run():
        broker = PTCToolBroker({}, req=SimpleNamespace(session_id="s", workspace_id="w"), allow_unscoped=True)
        try:
            return await run_ptc_code(code, broker=broker, cwd=str(folder), timeout_s=timeout_s,
                                      session_id="s", use_warm_pool=warm)
        finally:
            await workers.aclose_all()

    return asyncio.run(run())


@pytest.mark.skipif(sys.platform != "win32", reason="the sandboxes elsewhere decide what code may start")
@pytest.mark.parametrize("warm", [False, True])
def test_a_program_the_code_starts_reads_an_empty_stdin(tmp_path, monkeypatch, warm):
    result = _run(
        "import subprocess, sys\n"
        "read = 'import sys; print(len(sys.stdin.read()))'\n"
        "return subprocess.run([sys.executable, '-c', read], capture_output=True, text=True, timeout=20).stdout\n",
        tmp_path, warm=warm, monkeypatch=monkeypatch, timeout_s=30.0)
    assert (result.ok, result.return_value) == (True, "0\n"), result


@pytest.mark.skipif(sys.platform != "win32", reason="a Windows Job Object holds the tree")
@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("streams", ["", "stdin=-3, stdout=-3, stderr=-3"], ids=["shared output", "no output"])
def test_a_program_left_running_by_code_that_ended_goes_on(tmp_path, monkeypatch, warm, streams):
    import os
    import signal

    from openprogram.host._platform.processes import process_alive

    result = _run(
        "import subprocess, sys\n"
        f"return subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], {streams}).pid\n",
        tmp_path, warm=warm, monkeypatch=monkeypatch, timeout_s=20.0)
    assert result.ok, result
    try:
        deadline = time.monotonic() + 0.5  # an ended job takes a moment to end its members
        while time.monotonic() < deadline:
            assert process_alive(result.return_value)
    finally:
        os.kill(result.return_value, signal.SIGTERM)


CHILD = "import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); time.sleep(60)"


@pytest.mark.skipif(sys.platform != "win32", reason="a Windows Job Object ends the tree")
@pytest.mark.parametrize("warm", [False, True])
def test_a_timeout_ends_the_processes_the_code_started(tmp_path, monkeypatch, warm):
    from openprogram.host._platform.processes import process_alive

    started = tmp_path / "pid"
    code = (
        "import os, subprocess, sys, time\n"
        f"subprocess.Popen([sys.executable, '-c', {CHILD!r}, {str(started)!r}],\n"
        "                 stdin=subprocess.DEVNULL)\n"
        "time.sleep(60)\n"
    )
    result = _run(code, tmp_path, warm=warm, monkeypatch=monkeypatch, timeout_s=8.0)
    assert not result.ok and "timed out" in result.error, result
    assert result.isolation_mode == "host"
    child = int(started.read_text())
    deadline = time.monotonic() + 5  # a terminated process takes a moment to disappear
    while process_alive(child) and time.monotonic() < deadline:
        pass
    assert not process_alive(child)
