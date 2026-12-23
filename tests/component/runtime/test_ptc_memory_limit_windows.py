"""On Windows a Job Object limits the memory of the interpreter ``ptc_execute`` runs code in."""
from __future__ import annotations

import asyncio
import subprocess
import sys
from types import SimpleNamespace

import pytest

from openprogram.host._platform.process_ownership import ProcessTreeOwner
from openprogram.programs._host.runtime import current_tool
from openprogram.programs.tools.code.ptc_execute import ptc_execute
from openprogram.runtime.ptc import PTCToolBroker, pool, run_ptc_code

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="a Windows Job Object sets the limit")

MIB = 1024 * 1024
#: ``bytes(n)`` commits the memory without touching it, so the tests need none.
TOO_MUCH = 300 * MIB
CHILD = f"import sys; sys.stdin.read(1)\ntry: bytes({TOO_MUCH}); print('allocated')\nexcept MemoryError: print('refused')"


@pytest.mark.parametrize("warm", [False, True])
def test_code_and_what_it_starts_stay_within_the_limit(tmp_path, monkeypatch, warm):
    monkeypatch.delenv("OPENPROGRAM_PTC_ISOLATION", raising=False)
    workers = pool.WarmSandboxPool()
    monkeypatch.setattr(pool, "get_warm_ptc_pool", lambda: workers)

    async def run(code, limit):
        broker = PTCToolBroker({}, req=SimpleNamespace(session_id="s", workspace_id="w"), allow_unscoped=True)
        return await run_ptc_code(code, broker=broker, cwd=str(tmp_path), timeout_s=60.0, memory_limit_mb=limit,
                                  session_id="s", use_warm_pool=warm)

    async def session():
        try:
            return [
                await run(f"return len(bytes({TOO_MUCH}))", 128),
                await run("import subprocess, sys\n"
                          f"return subprocess.run([sys.executable, '-c', {CHILD!r}], capture_output=True, text=True).stdout",
                          128),
                await run(f"return len(bytes({TOO_MUCH}))", 0),
            ]
        finally:
            await workers.aclose_all()

    refused, child, unlimited = asyncio.run(session())
    assert not refused.ok and "MemoryError" in refused.error, refused
    assert refused.isolation_mode == "host"  # a limit is no sandbox
    assert (child.ok, child.return_value) == (True, "refused\n"), child
    assert (unlimited.ok, unlimited.return_value) == (True, TOO_MUCH), unlimited


@pytest.mark.parametrize("warm", [False, True])
def test_a_library_gets_few_threads_under_the_limit(tmp_path, monkeypatch, warm):
    """NumPy's OpenBLAS commits a buffer per thread, by default one per logical processor."""
    monkeypatch.delenv("OPENPROGRAM_PTC_ISOLATION", raising=False)
    workers = pool.WarmSandboxPool()
    monkeypatch.setattr(pool, "get_warm_ptc_pool", lambda: workers)
    child = "import os; print(os.environ.get('OMP_NUM_THREADS'))"
    code = ("import subprocess, sys\n"
            f"return subprocess.run([sys.executable, '-c', {child!r}], capture_output=True, text=True).stdout.strip()")

    async def session():
        try:
            answers = []
            for options in ({}, {"memory_limit_mb": 0}):
                broker = PTCToolBroker({}, req=SimpleNamespace(session_id="s", workspace_id="w"), allow_unscoped=True)
                answers.append(await run_ptc_code(code, broker=broker, cwd=str(tmp_path), timeout_s=60.0,
                                                  session_id="s", use_warm_pool=warm, **options))
            return answers
        finally:
            await workers.aclose_all()

    limited, unlimited = asyncio.run(session())
    assert (limited.ok, limited.return_value) == (True, "4"), limited
    assert (unlimited.ok, unlimited.return_value) == (True, "None"), unlimited


def test_the_description_states_the_limit(monkeypatch):
    monkeypatch.delenv("OPENPROGRAM_PTC_ISOLATION", raising=False)
    assert "can take 512 MB of memory" in current_tool(ptc_execute).description


@pytest.mark.parametrize("limit, answer", [(128 * MIB, "refused"), (0, "allocated")])
def test_a_program_left_running_keeps_its_limit(limit, answer):
    tree = ProcessTreeOwner(process_memory_bytes=limit)
    process = tree.popen([sys.executable, "-c", CHILD], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    tree.release()
    assert process.communicate("x", timeout=60)[0].strip() == answer
