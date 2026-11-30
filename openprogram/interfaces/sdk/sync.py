"""The blocking client: the asynchronous one on an event loop of its own.

``OpenProgram`` runs an :class:`AsyncOpenProgram` on a private loop in a
daemon thread and waits for each call there, so a script, a notebook or a
thread pool uses it without ``asyncio``. Events and results are the same
objects; an :class:`ApprovalRequest` or :class:`Question` from here answers
by blocking.
"""
from __future__ import annotations

import asyncio
import dataclasses
import threading
from typing import Any, Callable, Iterator

from openprogram.interfaces.sdk import events as ev
from openprogram.interfaces.sdk.client import AsyncOpenProgram, AsyncProgramRun, AsyncSession, AsyncTurn


class _Loop:
    """One event loop in a daemon thread; :meth:`call` runs a coroutine there and waits."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, name="openprogram-sdk",
                                        daemon=True)
        self._thread.start()

    def call(self, coroutine) -> Any:
        if threading.current_thread() is self._thread:
            raise RuntimeError("a blocking OpenProgram call from inside one of its own callbacks")
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result()

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(5)
        if not self._thread.is_alive():
            self.loop.close()


def _blocking(loop: _Loop, event: ev.Event) -> ev.Event:
    """``event`` answering by blocking, for an event that waits for an answer."""
    answer = getattr(event, "_answer", None)
    if answer is None:
        return event
    return dataclasses.replace(event, _answer=lambda *args: loop.call(answer(*args)))


class _Followed:
    """The blocking face of a turn or a Program run."""

    def __init__(self, loop: _Loop, inner) -> None:
        self._loop = loop
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        if name in ("session_id", "execution_id", "status", "msg_id", "node_id", "name",
                    "permission_mode", "request_id"):
            return getattr(self._inner, name)
        raise AttributeError(name)

    def __iter__(self) -> Iterator[ev.Event]:
        stream = self._inner.__aiter__()
        while True:
            try:
                event = self._loop.call(stream.__anext__())
            except StopAsyncIteration:
                return
            yield _blocking(self._loop, event)

    def cancel(self) -> None:
        """Stop it."""
        self._loop.call(self._inner.cancel())


class Turn(_Followed):
    """A turn the Worker runs: iterate it for events, :meth:`result` waits for its end."""

    _inner: AsyncTurn

    def result(self) -> ev.TurnResult:
        """Wait for the turn's end. A failed or refused turn raises."""
        return self._loop.call(self._inner.result())


class ProgramRun(_Followed):
    """A Program entry running on the Worker."""

    _inner: AsyncProgramRun

    def result(self) -> ev.ProgramResult:
        """Wait for the run's end; a failed run raises :class:`ProgramFailed`."""
        return self._loop.call(self._inner.result())


class Session:
    """One conversation; see :class:`AsyncSession`."""

    def __init__(self, loop: _Loop, inner: AsyncSession) -> None:
        self._loop = loop
        self._inner = inner

    @property
    def id(self) -> str:
        return self._inner.id

    def __repr__(self) -> str:
        return f"Session({self.id!r})"

    def send(self, text: str, **options: Any) -> Turn:
        """Send ``text``; returns the turn (see :meth:`AsyncSession.send`)."""
        return Turn(self._loop, self._loop.call(self._inner.send(text, **options)))

    def run(self, text: str, *, on_approval: Callable[[ev.ApprovalRequest], Any] | None = None,
            on_question: Callable[[ev.Question], Any] | None = None,
            on_text: Callable[[str], Any] | None = None, **options: Any) -> ev.TurnResult:
        """Send ``text`` and wait for the reply (see :meth:`AsyncSession.run`).

        The handlers run in this thread, so they may block or prompt.
        """
        if on_approval is None and on_question is None:
            options.setdefault("interactive", False)
        turn = self.send(text, **options)
        for event in turn:
            if isinstance(event, ev.TextDelta) and on_text is not None:
                on_text(event.text)
            elif isinstance(event, ev.ApprovalRequest):
                verdict = on_approval(event) if on_approval is not None else False
                if verdict:
                    event.approve(verdict if isinstance(verdict, str) else "once")
                else:
                    event.deny()
            elif isinstance(event, ev.Question):
                answer = on_question(event) if on_question is not None else None
                if answer is None:
                    event.decline()
                else:
                    event.answer(answer)
        return turn.result()

    def set_model(self, model: str) -> None:
        """Keep ``model`` (``provider/model``) for this conversation's later turns."""
        self._loop.call(self._inner.set_model(model))

    def messages(self) -> list[ev.Message]:
        """The messages of the conversation's current branch."""
        return self._loop.call(self._inner.messages())

    def run_program(self, name: str, **arguments: Any) -> ProgramRun:
        """Start Program entry ``name`` in this conversation."""
        return ProgramRun(self._loop, self._loop.call(self._inner.run_program(name, **arguments)))


class OpenProgram:
    """A blocking client of one Worker; see :class:`AsyncOpenProgram` for the arguments.

    ``with OpenProgram() as op:`` connects (starting this profile's Worker
    when none runs) and closes at the end of the block.
    """

    def __init__(self, *, url: str | None = None, token: str | None = None,
                 start: bool = True) -> None:
        self._loop = _Loop()
        self._client = self._loop.call(_build(url, token, start))
        self._closed = False

    def __enter__(self) -> "OpenProgram":
        self._loop.call(self._client._connected())
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    @property
    def server(self) -> dict:
        """Who the Worker says it is."""
        return self._client.server

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._loop.call(self._client.close())
        finally:
            self._loop.stop()

    def session(self, session_id: str | None = None, *, agent: str | None = None,
                project: str | None = None) -> Session:
        """A conversation: ``session_id`` resumes one, none starts a new one."""
        return Session(self._loop, self._client.session(session_id, agent=agent, project=project))

    def sessions(self) -> list[ev.SessionInfo]:
        """Every conversation, most recently updated first."""
        return self._loop.call(self._client.sessions())

    def agents(self) -> list[ev.AgentInfo]:
        """The saved Agents."""
        return self._loop.call(self._client.agents())

    def models(self) -> list[ev.ModelInfo]:
        """The models enabled in Settings."""
        return self._loop.call(self._client.models())

    def run_program(self, name: str, arguments: dict | None = None, *,
                    session_id: str | None = None) -> ProgramRun:
        """Start Program entry ``name`` with ``arguments``."""
        return ProgramRun(self._loop, self._loop.call(
            self._client.run_program(name, arguments, session_id=session_id)))


async def _build(url, token, start) -> AsyncOpenProgram:
    # Made on the client's own loop, where its lock and tasks live.
    return AsyncOpenProgram(url=url, token=token, start=start)


__all__ = ["OpenProgram", "ProgramRun", "Session", "Turn"]
