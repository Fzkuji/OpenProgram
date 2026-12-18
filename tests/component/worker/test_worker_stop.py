"""A stopped worker ends within its stop budget, whatever its pool threads are doing.

Python joins every ``asyncio.to_thread`` thread before it exits. The import
of other apps' conversations runs its passes in one, and a first pass over a
large profile takes minutes: a worker sent SIGTERM said "stopping...", saved
everything and then waited for that pass until it was killed. The pass now
ends at its next conversation once the worker stops, and whatever is still
running after the worker let its profile go ends with the process.
"""
from __future__ import annotations

import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from openprogram.host._platform import stopping

ROOT = Path(__file__).resolve().parents[3]


def test_a_pool_thread_still_running_does_not_hold_the_exit(tmp_path):
    code = textwrap.dedent("""
        import asyncio, threading, time
        from openprogram.operations.worker import runner

        started = threading.Event()

        def long_pass():
            started.set()
            time.sleep(60)

        def serve():
            asyncio.run(asyncio.to_thread(long_pass))

        threading.Thread(target=serve, daemon=True).start()
        started.wait(10)
        runner._bound_exit(0.2)
    """)
    began = time.monotonic()
    done = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, capture_output=True, text=True,
                          env={"PYTHONPATH": str(ROOT), "HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
                          timeout=50)
    assert done.returncode == 0, done.stderr[-2000:]
    assert time.monotonic() - began < 20
    assert "ending threads still running: asyncio_" in done.stdout
    assert "in long_pass" in done.stdout or "in sleep" in done.stdout, done.stdout


def test_the_exit_bound_names_what_was_left(capsys):
    from openprogram.operations.worker import runner

    ended = []
    runner._bound_exit(0.01, exit=ended.append).join(5)
    assert ended == [0]


def test_the_exit_bound_never_cuts_an_import_in_half(capsys):
    """An imported conversation is recorded in the import ledger only when its
    pass ends; ended before that, the next pass would import it again. The
    backstop waits for the pass, and names it with what it is doing."""
    import threading

    from openprogram.operations.worker import runner

    ended, release, marked = [], threading.Event(), threading.Event()

    def importing():
        with stopping.items():
            stopping.working_on("importing claude_code conversation c1")
            marked.set()
            release.wait(5)

    worker = threading.Thread(target=importing, name="asyncio_7")
    worker.start()
    marked.wait(5)
    bound = runner._bound_exit(0.01, item_grace=5, exit=ended.append)
    time.sleep(0.3)
    assert ended == [], "ended while a conversation was half imported"
    release.set()
    bound.join(5)
    worker.join(5)
    assert ended == [0]

    stuck = threading.Event()

    def stuck_import():
        with stopping.items():
            stopping.working_on("importing codex thread t9")
            stuck.wait(5)

    worker = threading.Thread(target=stuck_import, name="asyncio_8")
    worker.start()
    time.sleep(0.05)
    runner._bound_exit(0.01, item_grace=0.1, exit=ended.append).join(5)
    stuck.set()
    worker.join(5)
    assert "asyncio_8 importing codex thread t9" in capsys.readouterr().out


def test_both_import_passes_mark_their_conversations_until_the_ledger_is_saved():
    import inspect

    from openprogram.state.store.session.external_import import app_sync, codex_sync

    for module in (app_sync, codex_sync):
        source = inspect.getsource(module.sync)
        assert "with stopping.items(), locked(ledger_root) as ledger:" in source
        assert source.index("stopping.requested()") < source.index("stopping.working_on(")


class _Untouchable:
    def __getattr__(self, name):
        raise AssertionError(f"a stopping worker read {name} of a conversation")


@pytest.fixture
def stopped():
    stopping.begin()
    yield
    stopping.clear()


def test_an_app_import_pass_ends_when_the_worker_stops(tmp_path, stopped):
    from openprogram.state.store.session.external_import import app_sync
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    try:
        assert app_sync.sync(store=store, ledger_root=tmp_path / "ledger", found=[_Untouchable()]) == []
    finally:
        store.close()


def test_a_codex_import_pass_ends_when_the_worker_stops(tmp_path, stopped):
    from openprogram.state.store.session.external_import import codex_sync
    from openprogram.state.store.session.session_store import SessionStore

    store = SessionStore(tmp_path / "sessions")
    try:
        assert codex_sync.sync(home=tmp_path / "codex", store=store, ledger_root=tmp_path / "ledger",
                               found=[_Untouchable()]) == []
    finally:
        store.close()


def test_the_worker_announces_its_stop_before_it_lets_go_of_anything():
    import inspect

    from openprogram.operations.worker import runner

    source = inspect.getsource(runner.run_foreground)
    assert source.index('worker_print("stopping...")') < source.index("_announce_stop()") \
        < source.index("drain_active_work(")
    assert source.index("lock.release()\n        _bound_exit()") > source.index("clear_pid_file()")


def test_the_stop_ends_goal_continuations_waiting_out_their_delay(monkeypatch):
    """A failed Goal turn's continuation sleeps before it resumes the Goal; a
    stopping Worker stops it instead of leaving it to act after the stop."""
    import types

    from openprogram.operations.worker import runner

    asked = []
    fake = types.ModuleType(runner._GOAL_CONTINUATIONS)
    fake.stop_waiting_continuations = lambda timeout: asked.append(timeout)
    monkeypatch.setitem(sys.modules, runner._GOAL_CONTINUATIONS, fake)
    try:
        runner._announce_stop()
        assert stopping.requested()
        assert asked == [1.0]
    finally:
        stopping.clear()


def test_the_stop_loads_no_goal_module_to_do_it(monkeypatch):
    from openprogram.operations.worker import runner

    monkeypatch.delitem(sys.modules, runner._GOAL_CONTINUATIONS, raising=False)
    try:
        runner._announce_stop()
        assert runner._GOAL_CONTINUATIONS not in sys.modules
    finally:
        stopping.clear()


def test_the_goal_module_still_offers_the_stop():
    from openprogram.operations.worker import runner
    import importlib

    assert callable(importlib.import_module(runner._GOAL_CONTINUATIONS).stop_waiting_continuations)
