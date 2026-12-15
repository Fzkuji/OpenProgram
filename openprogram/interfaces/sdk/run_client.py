"""Deprecated: the headless run client, now part of :class:`AsyncOpenProgram`.

``AsyncOpenProgram(socket=False)`` (or the blocking ``OpenProgram``) does
everything these classes did, over HTTP only, with the trace bound where a
call is made going with it:

=====================================  ==========================================
``start_function_run(name, kwargs=)``  ``op.executions.start(name, arguments)``
``start_workflow_run(name, ...)``      ``op.workflows.run(name, ...)``
``get_run(id)``                        ``op.executions.get(id)``
``get_run_events(id)``                 ``op.executions.list_events(id)``
``wait(id)``                           ``op.executions.wait(id)``
``cancel_run(id)``                     ``op.executions.cancel(id)``
``cancel_run(id, workflow=True)``      ``op.workflows.runs.cancel(id)``
``send_signal(id, key)``               ``op.executions.signal(id, key)``
``stream_events(...)``                 ``op.events.stream(...)``
``stream_events(workflow_run_id=)``    ``op.workflows.runs.stream(id)``
``register_webhook(url, ...)``         ``op.webhooks.create(url, ...)``
=====================================  ==========================================

The classes stay as thin wrappers over those calls; constructing one warns.
"""
from __future__ import annotations

import contextlib
import warnings
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any

from openprogram.interfaces.sdk.connection import DEFAULT_MAX_FRAME_BYTES


_END = object()


def _deprecated(name: str, replacement: str) -> None:
    warnings.warn(f"{name} is deprecated; use {replacement} instead", DeprecationWarning, stacklevel=3)


@contextlib.contextmanager
def _traced(traceparent: str | None):
    """Bind ``traceparent`` for the calls inside, so their requests carry it."""
    from openprogram.state.trace_context import bind_trace_context, parse_traceparent

    parsed = parse_traceparent(traceparent)
    if parsed is None:
        yield
        return
    trace_id, span_id, _flags = parsed
    with bind_trace_context(trace_id=trace_id, span_id=span_id):
        yield


def _start(op: Any, *, function: str | None, workflow: str | None, kwargs: dict | None,
           input_data: dict | None, session_id: str | None, project_id: str | None,
           workspace_id: str | None, execution_id: str | None, max_concurrency: int | None,
           response_format: Any, client_request_id: str | None) -> Any:
    if bool(function) == bool(workflow):
        raise ValueError("Specify exactly one of function=... or workflow=...")
    if workflow:
        return op.workflows.run(workflow, input_data=input_data if input_data is not None else kwargs,
                                session_id=session_id, workspace_id=workspace_id,
                                execution_id=execution_id, max_concurrency=max_concurrency)
    return op.executions.start(function, kwargs if kwargs is not None else input_data,
                               session_id=session_id, project_id=project_id,
                               response_format=response_format, client_request_id=client_request_id)


class AsyncRunClient:
    """Deprecated: use ``AsyncOpenProgram(socket=False)``; see the module docstring.

    ``timeout_s`` is no longer used: requests take the client's own timeout.
    ``stream_timeout_s`` is the default limit of :meth:`stream_events`.
    """

    def __init__(self, *, url: str | None = None, token: str | None = None, start: bool = True,
                 timeout_s: float = 30.0, stream_timeout_s: float = 300.0) -> None:
        from openprogram.interfaces.sdk.client import AsyncOpenProgram

        _deprecated("AsyncRunClient", "AsyncOpenProgram(socket=False)")
        self._op = AsyncOpenProgram(url=url, token=token, start=start, socket=False)
        self._stream_timeout_s = float(stream_timeout_s)

    async def __aenter__(self) -> AsyncRunClient:
        await self._op.__aenter__()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._op.close()

    async def start_function_run(self, name: str, *, kwargs: dict[str, Any] | None = None,
                                 session_id: str | None = None, project_id: str | None = None,
                                 response_format: dict[str, Any] | None = None,
                                 client_request_id: str | None = None,
                                 traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return await self._op.executions.start(name, kwargs, session_id=session_id,
                                                   project_id=project_id, response_format=response_format,
                                                   client_request_id=client_request_id)

    async def start_workflow_run(self, name: str, *, input_data: dict[str, Any] | None = None,
                                 session_id: str | None = None, workspace_id: str | None = None,
                                 execution_id: str | None = None, max_concurrency: int | None = None,
                                 traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return await self._op.workflows.run(name, input_data=input_data, session_id=session_id,
                                                workspace_id=workspace_id, execution_id=execution_id,
                                                max_concurrency=max_concurrency)

    async def start_run(self, *, function: str | None = None, workflow: str | None = None,
                        kwargs: dict[str, Any] | None = None, input_data: dict[str, Any] | None = None,
                        session_id: str | None = None, project_id: str | None = None,
                        workspace_id: str | None = None, execution_id: str | None = None,
                        max_concurrency: int | None = None, response_format: dict[str, Any] | None = None,
                        client_request_id: str | None = None,
                        traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return await _start(self._op, function=function, workflow=workflow, kwargs=kwargs,
                                input_data=input_data, session_id=session_id, project_id=project_id,
                                workspace_id=workspace_id, execution_id=execution_id,
                                max_concurrency=max_concurrency, response_format=response_format,
                                client_request_id=client_request_id)

    async def get_run(self, execution_id: str, *, conversation_session_id: str | None = None,
                      traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return await self._op.executions.get(execution_id, conversation_session_id=conversation_session_id)

    async def get_run_events(self, execution_id: str, *, after_sequence: int = 0,
                             conversation_session_id: str | None = None,
                             traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return await self._op.executions.list_events(execution_id, after_sequence=after_sequence,
                                                         conversation_session_id=conversation_session_id)

    async def cancel_run(self, execution_id: str, *, reason: str | None = None, workflow: bool = False,
                         expected_version: int = 0, command_id: str | None = None,
                         traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            if workflow:
                return await self._op.workflows.runs.cancel(execution_id, reason=reason)
            return await self._op.executions.cancel(execution_id, expected_version=expected_version,
                                                    command_id=command_id)

    async def send_signal(self, execution_id: str, signal_key: str, *, payload: Any = None,
                          traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return await self._op.executions.signal(execution_id, signal_key, payload=payload)

    async def stream_events(self, *, session_ids: Sequence[str] | None = None,
                            last_event_id: str | int | None = None, after_seq: int = 0, once: bool = False,
                            workflow_run_id: str | None = None, timeout_s: float | None = None,
                            max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
                            traceparent: str | None = None) -> AsyncIterator[dict[str, Any]]:
        limit = self._stream_timeout_s if timeout_s is None else timeout_s
        if workflow_run_id:
            stream = self._op.workflows.runs.stream(workflow_run_id, after_seq=after_seq,
                                                    last_event_id=last_event_id, timeout_s=limit,
                                                    max_frame_bytes=max_frame_bytes)
        else:
            stream = self._op.events.stream(session_ids=session_ids or (), after_seq=after_seq,
                                            last_event_id=last_event_id, once=once, timeout_s=limit,
                                            max_frame_bytes=max_frame_bytes)
        # The request goes out with the first item; the trace is bound only then,
        # so it does not stay bound in the caller between items.
        with _traced(traceparent):
            try:
                first = await stream.__anext__()
            except StopAsyncIteration:
                return
        yield first
        async for frame in stream:
            yield frame

    async def wait(self, execution_id: str, *, poll_interval_s: float = 0.5, timeout_s: float = 300.0,
                   conversation_session_id: str | None = None,
                   traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return await self._op.executions.wait(execution_id, timeout_s=timeout_s,
                                                  poll_interval_s=poll_interval_s,
                                                  conversation_session_id=conversation_session_id)

    async def register_webhook(self, url: str, *, event_types: Sequence[str] | None = None,
                               workspace_id: str = "default", secret: str | None = None,
                               traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return await self._op.webhooks.create(url, event_types=list(event_types) if event_types else None,
                                                  workspace_id=workspace_id, secret=secret)


class RunClient:
    """Deprecated: use ``OpenProgram(socket=False)``; see the module docstring."""

    def __init__(self, *, url: str | None = None, token: str | None = None, start: bool = True,
                 timeout_s: float = 30.0, stream_timeout_s: float = 300.0) -> None:
        from openprogram.interfaces.sdk.sync import OpenProgram

        _deprecated("RunClient", "OpenProgram(socket=False)")
        self._op = OpenProgram(url=url, token=token, start=start, socket=False)
        self._stream_timeout_s = float(stream_timeout_s)

    def __enter__(self) -> RunClient:
        self._op.__enter__()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def close(self) -> None:
        self._op.close()

    def start_function_run(self, name: str, *, kwargs: dict[str, Any] | None = None,
                           session_id: str | None = None, project_id: str | None = None,
                           response_format: dict[str, Any] | None = None,
                           client_request_id: str | None = None,
                           traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return self._op.executions.start(name, kwargs, session_id=session_id, project_id=project_id,
                                             response_format=response_format,
                                             client_request_id=client_request_id)

    def start_workflow_run(self, name: str, *, input_data: dict[str, Any] | None = None,
                           session_id: str | None = None, workspace_id: str | None = None,
                           execution_id: str | None = None, max_concurrency: int | None = None,
                           traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return self._op.workflows.run(name, input_data=input_data, session_id=session_id,
                                          workspace_id=workspace_id, execution_id=execution_id,
                                          max_concurrency=max_concurrency)

    def start_run(self, *, function: str | None = None, workflow: str | None = None,
                  kwargs: dict[str, Any] | None = None, input_data: dict[str, Any] | None = None,
                  session_id: str | None = None, project_id: str | None = None,
                  workspace_id: str | None = None, execution_id: str | None = None,
                  max_concurrency: int | None = None, response_format: dict[str, Any] | None = None,
                  client_request_id: str | None = None, traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return _start(self._op, function=function, workflow=workflow, kwargs=kwargs,
                          input_data=input_data, session_id=session_id, project_id=project_id,
                          workspace_id=workspace_id, execution_id=execution_id,
                          max_concurrency=max_concurrency, response_format=response_format,
                          client_request_id=client_request_id)

    def get_run(self, execution_id: str, *, conversation_session_id: str | None = None,
                traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return self._op.executions.get(execution_id, conversation_session_id=conversation_session_id)

    def get_run_events(self, execution_id: str, *, after_sequence: int = 0,
                       conversation_session_id: str | None = None,
                       traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return self._op.executions.list_events(execution_id, after_sequence=after_sequence,
                                                   conversation_session_id=conversation_session_id)

    def cancel_run(self, execution_id: str, *, reason: str | None = None, workflow: bool = False,
                   expected_version: int = 0, command_id: str | None = None,
                   traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            if workflow:
                return self._op.workflows.runs.cancel(execution_id, reason=reason)
            return self._op.executions.cancel(execution_id, expected_version=expected_version,
                                              command_id=command_id)

    def send_signal(self, execution_id: str, signal_key: str, *, payload: Any = None,
                    traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return self._op.executions.signal(execution_id, signal_key, payload=payload)

    def stream_events(self, *, session_ids: Sequence[str] | None = None,
                      last_event_id: str | int | None = None, after_seq: int = 0, once: bool = False,
                      workflow_run_id: str | None = None, timeout_s: float | None = None,
                      max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES,
                      traceparent: str | None = None) -> Iterator[dict[str, Any]]:
        limit = self._stream_timeout_s if timeout_s is None else timeout_s
        if workflow_run_id:
            stream = self._op.workflows.runs.stream(workflow_run_id, after_seq=after_seq,
                                                    last_event_id=last_event_id, timeout_s=limit,
                                                    max_frame_bytes=max_frame_bytes)
        else:
            stream = self._op.events.stream(session_ids=session_ids or (), after_seq=after_seq,
                                            last_event_id=last_event_id, once=once, timeout_s=limit,
                                            max_frame_bytes=max_frame_bytes)
        with _traced(traceparent):
            first = next(stream, _END)
        if first is _END:
            return
        yield first
        yield from stream

    def wait(self, execution_id: str, *, poll_interval_s: float = 0.5, timeout_s: float = 300.0,
             conversation_session_id: str | None = None, traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return self._op.executions.wait(execution_id, timeout_s=timeout_s, poll_interval_s=poll_interval_s,
                                            conversation_session_id=conversation_session_id)

    def register_webhook(self, url: str, *, event_types: Sequence[str] | None = None,
                         workspace_id: str = "default", secret: str | None = None,
                         traceparent: str | None = None) -> dict[str, Any]:
        with _traced(traceparent):
            return self._op.webhooks.create(url, event_types=list(event_types) if event_types else None,
                                            workspace_id=workspace_id, secret=secret)


__all__ = ["AsyncRunClient", "RunClient"]
