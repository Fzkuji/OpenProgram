"""The private event loop the blocking client runs the asynchronous one on."""
from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
import threading
from typing import Any, Iterator


class _Loop:
    """One event loop in a daemon thread; :meth:`call` runs a coroutine there and waits."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, name="openprogram-sdk",
                                        daemon=True)
        self._thread.start()

    def call(self, coroutine) -> Any:
        """Run ``coroutine`` on the loop and wait for it.

        It runs in a copy of this thread's context, so what the caller bound
        (a trace, a cancel scope) holds inside it.
        """
        if threading.current_thread() is self._thread:
            coroutine.close()
            raise RuntimeError("a blocking OpenProgram call from inside one of its own callbacks")
        context = contextvars.copy_context()
        result: concurrent.futures.Future = concurrent.futures.Future()

        def start() -> None:
            if result.cancelled():
                coroutine.close()
                return
            task = self.loop.create_task(coroutine, context=context)

            def finish(done: asyncio.Task) -> None:
                if done.cancelled():
                    result.cancel()
                    return
                if not result.set_running_or_notify_cancel():
                    return
                if done.exception() is not None:
                    result.set_exception(done.exception())
                else:
                    result.set_result(done.result())

            task.add_done_callback(finish)

        self.loop.call_soon_threadsafe(start)
        return result.result()

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(5)
        if not self._thread.is_alive():
            self.loop.close()


def iter_blocking(loop: _Loop, async_iterable: Any) -> Iterator[Any]:
    """``async_iterable`` iterated from this thread, one item at a time on ``loop``."""
    stream = async_iterable.__aiter__()
    try:
        while True:
            try:
                yield loop.call(stream.__anext__())
            except StopAsyncIteration:
                return
    finally:
        aclose = getattr(stream, "aclose", None)
        if callable(aclose):
            try:
                loop.call(aclose())
            except RuntimeError:
                pass


class Blocking:
    """The blocking face of one asynchronous resource namespace."""

    def __init__(self, loop: _Loop, inner: Any) -> None:
        self._loop = loop
        self._inner = inner

    def __repr__(self) -> str:
        return f"<{type(self).__name__}>"


__all__ = ["Blocking", "_Loop", "iter_blocking"]
