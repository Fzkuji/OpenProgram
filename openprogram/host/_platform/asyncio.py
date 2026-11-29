"""Platform asyncio."""
from __future__ import annotations
import sys as _sys


def install_asyncio_exception_handler(loop) -> None:
    """Install the small set of platform-specific asyncio workarounds.

    On Windows, CPython's proactor transport can report a peer reset from
    ``_call_connection_lost`` *after* the WebSocket has already completed its
    normal disconnect path.  The callback runs outside application code, so
    catching ``WebSocketDisconnect`` cannot prevent the noisy ``WinError
    10054`` traceback.  Suppress only that exact transport-teardown callback;
    every other loop exception keeps the caller's existing/default handling.
    """

    previous = loop.get_exception_handler()

    def _handler(active_loop, context) -> None:
        exception = context.get("exception")
        handle = context.get("handle")
        callback = getattr(handle, "_callback", None)
        owner = getattr(callback, "__self__", None)
        callback_name = getattr(callback, "__name__", "")
        owner_module = getattr(type(owner), "__module__", "")
        winerror = getattr(exception, "winerror", None)
        benign_windows_disconnect = (
            _sys.platform == "win32"
            and isinstance(exception, ConnectionResetError)
            and winerror == 10054
            and callback_name == "_call_connection_lost"
            and owner_module == "asyncio.proactor_events"
        )
        if benign_windows_disconnect:
            return
        if previous is not None:
            previous(active_loop, context)
        else:
            active_loop.default_exception_handler(context)

    loop.set_exception_handler(_handler)


#: Tasks started by :func:`run_in_background` that have not ended. The loop
#: holds its tasks only weakly, so an unreferenced task can be collected
#: before it finishes; this set is the reference that keeps each one alive.
_background: set = set()


def run_in_background(coro, *, what: str):
    """Start ``coro`` on the running loop without awaiting it, and see it through.

    The task is kept referenced until it ends, and a failure is logged with
    ``what`` instead of surfacing later as "Task exception was never
    retrieved". Raises ``RuntimeError`` (and closes ``coro``) when no loop is
    running on this thread.
    """
    import asyncio as _asyncio
    import logging as _logging

    try:
        loop = _asyncio.get_running_loop()
    except RuntimeError:
        coro.close()
        raise
    task = loop.create_task(coro)
    _background.add(task)

    def _finished(done) -> None:
        _background.discard(done)
        if done.cancelled():
            return
        error = done.exception()
        if error is not None:
            _logging.getLogger(__name__).warning("%s failed", what, exc_info=error)

    task.add_done_callback(_finished)
    return task
