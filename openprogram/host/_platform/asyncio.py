"""Platform asyncio."""
from __future__ import annotations
import sys as _sys


def install_asyncio_exception_handler(loop) -> None:
    """Install the small set of platform-specific asyncio workarounds.

    On Windows, CPython's proactor transport can report a peer reset from
    ``_call_connection_lost`` *after* the WebSocket has already completed its
    normal disconnect path.  The callback runs outside application code, so
    catching ``WebSocketDisconnect`` cannot prevent the noisy ``WinError
    10054`` traceback.  Suppress only that exact transport-teardown callback,
    and the failed half of an accept that ``_keep_accepting`` starts again;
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
        if benign_windows_disconnect or _is_repeated_accept(context):
            return
        if previous is not None:
            previous(active_loop, context)
        else:
            active_loop.default_exception_handler(context)

    loop.set_exception_handler(_handler)
    _keep_accepting(loop)


#: A client gone before its connection was accepted: ERROR_NETNAME_DELETED,
#: ERROR_CONNECTION_ABORTED, WSAENETRESET, WSAECONNABORTED, WSAECONNRESET.
_CLIENT_GONE = frozenset({64, 1236, 10052, 10053, 10054})


def _is_repeated_accept(context) -> bool:
    """Whether this is the proactor's own watcher of an accept whose client went away.

    The watcher awaits the same future as the accept and nobody awaits the
    watcher, so asyncio reports its error once more, as never retrieved.
    """
    if getattr(context.get("exception"), "winerror", None) not in _CLIENT_GONE:
        return False
    get_coro = getattr(context.get("future"), "get_coro", None)
    name = getattr(get_coro() if get_coro else None, "__qualname__", "")
    return name == "IocpProactor.accept.<locals>.accept_coro"


def _keep_accepting(loop) -> None:
    """Let a server outlive a client that goes away while it is being accepted.

    The proactor loop of Windows closes the listening socket when one accept
    fails, whatever the reason. An App killed in the middle of a connection
    then leaves a Worker that runs and answers nobody. The accept starts
    again instead. A loop without a proactor has no such trouble.
    """
    proactor = getattr(loop, "_proactor", None)
    if proactor is None:
        return
    accept_once = proactor.accept

    async def _accept(listener):
        while True:
            try:
                return await accept_once(listener)
            except OSError as error:
                if getattr(error, "winerror", None) not in _CLIENT_GONE or listener.fileno() == -1:
                    raise

    proactor.accept = lambda listener: loop.create_task(_accept(listener))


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


#: The Worker's event loop, set when its server starts; Programs schedule on
#: it (``programs/_host/context.py``). Kept here so the server need not
#: import the Programs layer to name it.
_worker_loop = None


def set_worker_loop(loop) -> None:
    global _worker_loop
    _worker_loop = loop


def worker_loop():
    """The Worker's event loop, or None outside a Worker's server."""
    return _worker_loop
