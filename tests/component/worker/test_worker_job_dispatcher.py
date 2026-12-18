from __future__ import annotations

from pathlib import Path


def test_worker_keeps_durable_job_dispatcher_alive() -> None:
    source = Path("openprogram/operations/worker/runner.py").read_text(encoding="utf-8")

    run = source[source.index("def run_foreground("):]
    web_started = run.index("start_web(port=port, open_browser=False)")
    # The dispatcher starts once the port answers (``_after_bind``), before
    # the scheduler, channels and daemons that hand it work.
    dispatcher_started = run.index("_after_bind()")
    dispatcher_stopped = run.index("shutdown_job_runner()")
    lock_released = run.rindex("lock.release()")
    after_bind = source[source.index("def _after_bind("):source.index("def _start_programs_watcher(")]

    assert "get_runner()" in after_bind
    assert web_started < dispatcher_started < run.index("scheduler_stop, scheduler_thread = start_in_worker()")
    assert dispatcher_stopped < lock_released


def test_self_update_recovery_precedes_scheduler_but_not_web() -> None:
    source = Path("openprogram/operations/worker/runner.py").read_text(encoding="utf-8")
    assert source.index("_after_bind()\n") < source.index("recover_pending_updates()")
    assert source.index("start_web(port=port, open_browser=False)") < source.index("recover_pending_updates()")
    assert source.index("recover_pending_updates()") < source.index("scheduler_stop, scheduler_thread = start_in_worker()")
