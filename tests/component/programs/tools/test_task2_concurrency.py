"""Component concurrency tests for Task 2: multi-tab AB-BA deadlock prevention and code_mode cancellation."""
from __future__ import annotations

import sys
import threading
import time

import pytest

from openprogram.programs.applications.browser import tabs as app_tabs
from openprogram.programs.tools.computer_use.computer_use.code_mode.sandbox.runner import (
    GuiPythonRunner,
    GuiRunnerError,
)


def test_concurrent_opposite_order_tab_batches_never_deadlock():
    drv = app_tabs.Driver()
    try:
        t1 = app_tabs.Tab(id="t1", window_id="w1", tab_id="1")
        t2 = app_tabs.Tab(id="t2", window_id="w1", tab_id="2")
        barrier = threading.Barrier(2)
        errors_seen: list[BaseException] = []

        def worker(order: list[app_tabs.Tab]):
            try:
                for _ in range(5):
                    with app_tabs.batch():
                        drv._hold(order[0])
                        try:
                            barrier.wait(timeout=0.3)
                        except threading.BrokenBarrierError:
                            pass
                        drv._hold(order[1])
            except BaseException as exc:
                errors_seen.append(exc)

        th_a = threading.Thread(target=worker, args=([t1, t2],))
        th_b = threading.Thread(target=worker, args=([t2, t1],))
        th_a.start()
        th_b.start()
        th_a.join(timeout=5.0)
        th_b.join(timeout=5.0)
        assert not th_a.is_alive() and not th_b.is_alive(), "AB-BA deadlock in browser tab batch locking!"
        assert errors_seen == []
    finally:
        drv._owner.shutdown()


@pytest.mark.skipif(sys.platform != "darwin", reason="strict macOS sandbox")
def test_gui_python_runner_aborts_promptly_when_cancelled_from_another_thread():
    cancelled = threading.Event()

    def check_cancelled():
        if cancelled.is_set():
            raise RuntimeError("cancelled by user stop")

    with GuiPythonRunner() as runner:
        stopper = threading.Timer(0.15, cancelled.set)
        stopper.start()
        try:
            t0 = time.monotonic()
            with pytest.raises(GuiRunnerError, match="execution cancelled"):
                runner.execute("import time\ntime.sleep(30)", timeout=30, check_cancelled=check_cancelled)
            assert time.monotonic() - t0 < 3.0
        finally:
            stopper.cancel()
