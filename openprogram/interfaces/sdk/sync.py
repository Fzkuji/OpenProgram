"""The blocking client: the asynchronous one on an event loop of its own.

``OpenProgram`` runs an :class:`AsyncOpenProgram` on a private loop in a
daemon thread and waits for each call there, so a script, a notebook or a
thread pool uses it without ``asyncio``. Events and results are the same
objects; an :class:`ApprovalRequest` or :class:`Question` from here answers
by blocking.
"""
from __future__ import annotations

import dataclasses
from typing import Any, Callable, Iterator, Sequence

from openprogram.interfaces.sdk import events as ev
from openprogram.interfaces.sdk._flat_names import install_flat_aliases
from openprogram.interfaces.sdk._loop import _Loop, iter_blocking
from openprogram.interfaces.sdk.sync_resources import BlockingNamespaces
from openprogram.interfaces.sdk.client import AsyncOpenProgram, AsyncProgramRun, AsyncSession, AsyncTurn
from openprogram.interfaces.sdk.middleware import SDKMiddleware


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

    def steer(self, text: str, *, attachments: list[dict] | None = None) -> dict:
        """Inject live steering instructions into this running turn."""
        return self._loop.call(self._inner.steer(text, attachments=attachments))

    def pause(self, *, reason: str | None = None) -> dict:
        """Pause the running turn at the next safe point."""
        return self._loop.call(self._inner.pause(reason=reason))

    def continue_turn(self) -> dict:
        """Resume a paused turn."""
        return self._loop.call(self._inner.continue_turn())

    def fork(self, *, manifest_id: str, checkpoint_id: str, proof_hash: str) -> dict:
        """Fork this turn's execution from a validated checkpoint."""
        return self._loop.call(self._inner.fork(
            manifest_id=manifest_id,
            checkpoint_id=checkpoint_id,
            proof_hash=proof_hash,
        ))

    def retry(self) -> dict:
        """Retry this turn's execution."""
        return self._loop.call(self._inner.retry())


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
                asks = on_question is not None and event.kind != ev.PROTECTED_FORM
                answer = on_question(event) if asks else None
                if answer is None:
                    event.decline()
                else:
                    event.answer(answer)
        return turn.result()

    def stream_object(self, text: str, schema: Any, **options: Any) -> Iterator[dict[str, Any] | Any]:
        """Synchronously iterate progressive partial structured objects then the validated result."""
        return iter_blocking(self._loop, self._inner.stream_object(text, schema, **options))

    def set_model(self, model: str) -> None:
        """Keep ``model`` (``provider/model``) for this conversation's later turns."""
        self._loop.call(self._inner.set_model(model))

    def messages(self) -> list[ev.Message]:
        """The messages of the conversation's current branch."""
        return self._loop.call(self._inner.messages())

    def run_program(self, name: str, **arguments: Any) -> ProgramRun:
        """Start Program entry ``name`` in this conversation."""
        return ProgramRun(self._loop, self._loop.call(self._inner.run_program(name, **arguments)))

    def archive(self) -> dict:
        """Archive this conversation (reversible)."""
        return self._loop.call(self._inner.archive())

    def unarchive(self) -> dict:
        """Unarchive this conversation."""
        return self._loop.call(self._inner.unarchive())

    def delete(self) -> dict:
        """Permanently delete this conversation on the Worker."""
        return self._loop.call(self._inner.delete())

    def fork_at(self, msg_id: str) -> dict:
        """Move HEAD to ``msg_id`` so the next turn forks a sibling branch."""
        return self._loop.call(self._inner.fork_at(msg_id))

    def retry_turn(self, msg_id: str) -> dict:
        """Retry user turn ``msg_id``."""
        return self._loop.call(self._inner.retry_turn(msg_id))


class OpenProgram(BlockingNamespaces):
    """A blocking client of one Worker; see :class:`AsyncOpenProgram` for the arguments.

    ``with OpenProgram() as op:`` connects (starting this profile's Worker
    when none runs) and closes at the end of the block. The resource
    namespaces (``op.sandboxes.create()``) are the asynchronous client's,
    blocking (see :mod:`~openprogram.interfaces.sdk.sync_resources`).
    """

    def __init__(self, *, url: str | None = None, token: str | None = None,
                 start: bool = True,
                 socket: bool = True,
                 middlewares: Sequence[SDKMiddleware] = (),
                 auto_reconnect: bool = False,
                 max_reconnect_attempts: int = 5,
                 reconnect_base_delay_s: float = 0.25) -> None:
        self._loop = _Loop()
        self._client = self._loop.call(_build(
            url, token, start, socket, middlewares,
            auto_reconnect, max_reconnect_attempts, reconnect_base_delay_s,
        ))
        self._closed = False
        self._attach_resources()

    def __enter__(self) -> "OpenProgram":
        try:
            self._loop.call(self._client.__aenter__())
        except BaseException:
            self.close()
            raise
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

    def stream_object(
        self,
        text: str,
        schema: Any,
        *,
        agent: str | None = None,
        project: str | None = None,
        **options: Any,
    ) -> Iterator[dict[str, Any] | Any]:
        """Start a conversation and stream progressive partial objects then the validated model."""
        return iter_blocking(
            self._loop,
            self._client.stream_object(
                text,
                schema,
                agent=agent,
                project=project,
                **options,
            ),
        )

    def health(self) -> dict:
        """Check Worker liveness and product version."""
        return self._loop.call(self._client.health())

    def attach_turn(self, session_id: str, execution_id: str, *, after_sequence: int = 0) -> Turn:
        """Attach to an existing execution and stream its events."""
        return Turn(self._loop, self._loop.call(
            self._client.attach_turn(session_id, execution_id, after_sequence=after_sequence)))



async def _build(url, token, start, socket=True, middlewares=(), auto_reconnect=False,
                 max_reconnect_attempts=5, reconnect_base_delay_s=0.25) -> AsyncOpenProgram:
    # Made on the client's own loop, where its lock and tasks live.
    return AsyncOpenProgram(
        url=url,
        token=token,
        start=start,
        socket=socket,
        middlewares=middlewares,
        auto_reconnect=auto_reconnect,
        max_reconnect_attempts=max_reconnect_attempts,
        reconnect_base_delay_s=reconnect_base_delay_s,
    )


install_flat_aliases(OpenProgram, BlockingNamespaces, blocking=True)

__all__ = ["OpenProgram", "ProgramRun", "Session", "Turn"]
