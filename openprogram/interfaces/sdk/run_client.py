"""Headless HTTP/SSE client for starting, monitoring, signalling, and streaming runs.

Uses only ``httpx`` (no WebSocket handshake or UI bootstrap) and communicates
solely with the Worker HTTP API, importing no ``openprogram.interfaces.server``
modules.
"""
from __future__ import annotations

import asyncio
import json
import time
import urllib.parse
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any

import httpx

from openprogram.interfaces.sdk.connection import Endpoint, resolve_endpoint
from openprogram.interfaces.sdk.errors import AuthenticationError, RequestError
from openprogram.state.trace_context import current_traceparent

_TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "timed_out", "aborted"})
_DEFAULT_MAX_FRAME_BYTES = 1_048_576


def _extract_error_info(resp: httpx.Response, raw_body: bytes) -> tuple[str, str | None, Any]:
    """Decode structured Worker error responses for HTTP >= 400."""
    text = raw_body.decode("utf-8", errors="replace")
    payload: Any = None
    msg = f"HTTP {resp.status_code}"
    code: str | None = None
    if text:
        try:
            payload = json.loads(text)
        except ValueError:
            payload = text[:512]
        if isinstance(payload, dict):
            err_val = payload.get("error") or payload.get("message")
            if isinstance(err_val, str) and err_val:
                msg = err_val
            raw_code = payload.get("code")
            if isinstance(raw_code, str) and raw_code:
                code = raw_code
        elif isinstance(payload, str) and payload:
            msg = payload[:256]
    return msg, code, payload


def _raise_for_status(resp: httpx.Response, raw_body: bytes) -> None:
    if resp.status_code < 400:
        return
    msg, code, payload = _extract_error_info(resp, raw_body)
    if resp.status_code in (401, 403):
        raise AuthenticationError(msg, code=code)
    raise RequestError(msg, status=resp.status_code, code=code, payload=payload)


def _build_headers(
    token: str,
    *,
    accept: str = "application/json",
    traceparent: str | None = None,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
    }
    tp = traceparent or current_traceparent()
    if tp:
        headers["traceparent"] = tp
    if extra:
        headers.update(extra)
    return headers


def _extract_status(run_payload: dict[str, Any]) -> str:
    snapshot = run_payload.get("snapshot")
    if isinstance(snapshot, dict) and isinstance(snapshot.get("status"), str):
        return snapshot["status"].strip().lower()
    data = run_payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("status"), str):
        return data["status"].strip().lower()
    run_obj = run_payload.get("run")
    if isinstance(run_obj, dict) and isinstance(run_obj.get("status"), str):
        return run_obj["status"].strip().lower()
    raw = run_payload.get("status")
    return raw.strip().lower() if isinstance(raw, str) else ""


def _parse_json_response(resp: httpx.Response) -> dict[str, Any]:
    _raise_for_status(resp, resp.content)
    if not resp.content:
        return {}
    try:
        parsed = resp.json()
    except ValueError as exc:
        raise RequestError(
            f"Invalid JSON response from Worker: {exc}",
            status=resp.status_code,
            code="invalid_json",
        ) from exc
    return parsed if isinstance(parsed, dict) else {"data": parsed}


class _SSEBlockParser:
    """Incremental line parser assembling SSE event frames with frame-size enforcement."""

    def __init__(self, *, max_frame_bytes: int = _DEFAULT_MAX_FRAME_BYTES) -> None:
        self._max_frame_bytes = max(1024, int(max_frame_bytes))
        self._event_id: str | None = None
        self._event_name: str = "message"
        self._data_lines: list[str] = []
        self._frame_bytes: int = 0

    def feed_line(self, line: str) -> dict[str, Any] | None:
        clean = line.rstrip("\r\n")
        encoded_len = len(clean.encode("utf-8"))
        if encoded_len > self._max_frame_bytes:
            raise RequestError(
                "SSE line exceeded max_frame_bytes",
                status=502,
                code="sse_frame_too_large",
            )
        if not clean:
            return self.flush()
        if clean.startswith(":"):
            return None
        self._frame_bytes += encoded_len
        if self._frame_bytes > self._max_frame_bytes:
            raise RequestError(
                "SSE frame exceeded max_frame_bytes",
                status=502,
                code="sse_frame_too_large",
            )
        if clean.startswith("id:"):
            self._event_id = clean[3:].strip()
        elif clean.startswith("event:"):
            name = clean[6:].strip()
            if name:
                self._event_name = name
        elif clean.startswith("data:"):
            val = clean[5:]
            if val.startswith(" "):
                val = val[1:]
            self._data_lines.append(val)
        return None

    def flush(self) -> dict[str, Any] | None:
        if not self._data_lines and self._event_id is None and self._event_name == "message":
            self._frame_bytes = 0
            return None
        raw_data = "\n".join(self._data_lines)
        parsed_data: Any = raw_data
        if raw_data:
            try:
                parsed_data = json.loads(raw_data)
            except ValueError:
                parsed_data = raw_data
        frame = {
            "id": self._event_id,
            "event": self._event_name,
            "data": parsed_data,
        }
        self._event_id = None
        self._event_name = "message"
        self._data_lines = []
        self._frame_bytes = 0
        return frame


def _stream_target_and_params(
    *,
    session_ids: Sequence[str] | None,
    after_seq: int,
    once: bool,
    workflow_run_id: str | None,
) -> tuple[str, list[tuple[str, str]]]:
    if workflow_run_id:
        quoted = urllib.parse.quote(workflow_run_id, safe="")
        params: list[tuple[str, str]] = []
        if after_seq > 0:
            params.append(("after_seq", str(after_seq)))
        return f"/api/workflows/runs/{quoted}/stream", params
    params = []
    if session_ids:
        for sid in session_ids:
            if sid:
                params.append(("session_id", str(sid)))
    if after_seq > 0:
        params.append(("after_seq", str(after_seq)))
    if once:
        params.append(("once", "true"))
    return "/api/events/stream", params


class AsyncRunClient:
    """Asynchronous headless HTTP/SSE client for OpenProgram runs and workflows."""

    def __init__(
        self,
        *,
        url: str | None = None,
        token: str | None = None,
        start: bool = True,
        timeout_s: float = 30.0,
        stream_timeout_s: float = 300.0,
    ) -> None:
        self._url = url
        self._token = token
        self._start = start
        self._timeout_s = float(timeout_s)
        self._stream_timeout_s = float(stream_timeout_s)
        self._endpoint: Endpoint | None = None
        self._http: httpx.AsyncClient | None = None
        self._lock: asyncio.Lock | None = None

    async def __aenter__(self) -> AsyncRunClient:
        await self._ensure_client()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self.aclose()

    async def _ensure_client(self) -> tuple[Endpoint, httpx.AsyncClient]:
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._endpoint is None:
                self._endpoint = await asyncio.to_thread(
                    resolve_endpoint, self._url, self._token, start=self._start,
                )
            if self._http is None or self._http.is_closed:
                self._http = httpx.AsyncClient(
                    base_url=self._endpoint.origin,
                    timeout=httpx.Timeout(self._timeout_s, connect=10.0),
                    trust_env=False,
                    follow_redirects=False,
                )
            return self._endpoint, self._http

    async def aclose(self) -> None:
        """Close the underlying HTTP client pool."""
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
        self._http = None

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | Sequence[tuple[str, str]] | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        endpoint, client = await self._ensure_client()
        headers = _build_headers(endpoint.token, traceparent=traceparent)
        resp = await client.request(
            method,
            path,
            headers=headers,
            json=json_body,
            params=params,
        )
        return _parse_json_response(resp)

    async def start_function_run(
        self,
        name: str,
        *,
        kwargs: dict[str, Any] | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        response_format: dict[str, Any] | None = None,
        client_request_id: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Invoke a registered Agent method headless via ``POST /api/function/{name}``."""
        body: dict[str, Any] = {"kwargs": dict(kwargs or {})}
        if session_id is not None:
            body["session_id"] = session_id
        if project_id is not None:
            body["project_id"] = project_id
        if response_format is not None:
            body["response_format"] = response_format
        if client_request_id is not None:
            body["client_request_id"] = client_request_id
        quoted = urllib.parse.quote(name, safe="")
        return await self._request_json(
            "POST", f"/api/function/{quoted}", json_body=body, traceparent=traceparent,
        )

    async def start_workflow_run(
        self,
        name: str,
        *,
        input_data: dict[str, Any] | None = None,
        session_id: str | None = None,
        workspace_id: str | None = None,
        execution_id: str | None = None,
        max_concurrency: int | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Start a workflow execution via ``POST /api/workflows/{name}/run``."""
        body: dict[str, Any] = {}
        if input_data is not None:
            body["input_data"] = dict(input_data)
        if session_id is not None:
            body["session_id"] = session_id
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        if execution_id is not None:
            body["execution_id"] = execution_id
        if max_concurrency is not None:
            body["max_concurrency"] = int(max_concurrency)
        quoted = urllib.parse.quote(name, safe="")
        return await self._request_json(
            "POST", f"/api/workflows/{quoted}/run", json_body=body, traceparent=traceparent,
        )

    async def start_run(
        self,
        *,
        function: str | None = None,
        workflow: str | None = None,
        kwargs: dict[str, Any] | None = None,
        input_data: dict[str, Any] | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        workspace_id: str | None = None,
        execution_id: str | None = None,
        max_concurrency: int | None = None,
        response_format: dict[str, Any] | None = None,
        client_request_id: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Start either a workflow run (``workflow=...``) or function run (``function=...``)."""
        if bool(function) == bool(workflow):
            raise ValueError("Specify exactly one of function=... or workflow=...")
        if workflow:
            return await self.start_workflow_run(
                workflow,
                input_data=input_data if input_data is not None else kwargs,
                session_id=session_id,
                workspace_id=workspace_id,
                execution_id=execution_id,
                max_concurrency=max_concurrency,
                traceparent=traceparent,
            )
        assert function is not None
        return await self.start_function_run(
            function,
            kwargs=kwargs if kwargs is not None else input_data,
            session_id=session_id,
            project_id=project_id,
            response_format=response_format,
            client_request_id=client_request_id,
            traceparent=traceparent,
        )

    async def get_run(
        self,
        execution_id: str,
        *,
        conversation_session_id: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Fetch an execution snapshot via ``GET /api/execution/{execution_id}``."""
        quoted = urllib.parse.quote(execution_id, safe="")
        params = (
            {"conversation_session_id": conversation_session_id}
            if conversation_session_id
            else None
        )
        return await self._request_json(
            "GET", f"/api/execution/{quoted}", params=params, traceparent=traceparent,
        )

    async def get_run_events(
        self,
        execution_id: str,
        *,
        after_sequence: int = 0,
        conversation_session_id: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Fetch execution replay events via ``GET /api/execution/{execution_id}/events``."""
        quoted = urllib.parse.quote(execution_id, safe="")
        params: dict[str, Any] = {"after_sequence": int(after_sequence)}
        if conversation_session_id:
            params["conversation_session_id"] = conversation_session_id
        return await self._request_json(
            "GET", f"/api/execution/{quoted}/events", params=params, traceparent=traceparent,
        )

    async def cancel_run(
        self,
        execution_id: str,
        *,
        reason: str | None = None,
        workflow: bool = False,
        expected_version: int = 0,
        command_id: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Cancel a workflow or execution run."""
        if workflow:
            quoted = urllib.parse.quote(execution_id, safe="")
            body = {"reason": reason} if reason else {}
            return await self._request_json(
                "POST", f"/api/workflows/runs/{quoted}/cancel", json_body=body, traceparent=traceparent,
            )
        cmd_body = {
            "type": "execution.command",
            "action": "execution.cancel",
            "command_id": command_id or f"sdk_cancel_{uuid.uuid4().hex}",
            "execution_id": execution_id,
            "expected_version": max(0, int(expected_version)),
            "payload": {},
        }
        return await self._request_json(
            "POST", "/api/execution/cancel", json_body=cmd_body, traceparent=traceparent,
        )

    async def send_signal(
        self,
        execution_id: str,
        signal_key: str,
        *,
        payload: Any = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Deliver a durable workflow/execution signal via ``POST /api/execution/{id}/signal``."""
        quoted = urllib.parse.quote(execution_id, safe="")
        body: dict[str, Any] = {"signal_key": signal_key}
        if payload is not None:
            body["payload"] = payload
        return await self._request_json(
            "POST", f"/api/execution/{quoted}/signal", json_body=body, traceparent=traceparent,
        )

    async def stream_events(
        self,
        *,
        session_ids: Sequence[str] | None = None,
        last_event_id: str | int | None = None,
        after_seq: int = 0,
        once: bool = False,
        workflow_run_id: str | None = None,
        timeout_s: float | None = None,
        max_frame_bytes: int = _DEFAULT_MAX_FRAME_BYTES,
        traceparent: str | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream SSE events from ``/api/events/stream`` or ``/api/workflows/runs/{id}/stream``."""
        endpoint, client = await self._ensure_client()
        path, params = _stream_target_and_params(
            session_ids=session_ids,
            after_seq=after_seq,
            once=once,
            workflow_run_id=workflow_run_id,
        )
        extra = {"Last-Event-ID": str(last_event_id)} if last_event_id is not None else None
        headers = _build_headers(
            endpoint.token,
            accept="text/event-stream",
            traceparent=traceparent,
            extra=extra,
        )
        stream_limit = self._stream_timeout_s if timeout_s is None else float(timeout_s)
        deadline = time.monotonic() + stream_limit if stream_limit > 0 else None
        read_timeout = stream_limit if stream_limit > 0 else None
        parser = _SSEBlockParser(max_frame_bytes=max_frame_bytes)
        try:
            async with client.stream(
                "GET",
                path,
                headers=headers,
                params=params,
                timeout=httpx.Timeout(None, connect=10.0, read=read_timeout),
            ) as resp:
                if resp.status_code >= 400:
                    body = await resp.aread()
                    _raise_for_status(resp, body)
                async for line in resp.aiter_lines():
                    if deadline is not None and time.monotonic() > deadline:
                        raise TimeoutError("SSE stream exceeded timeout_s")
                    frame = parser.feed_line(line)
                    if frame is not None:
                        yield frame
                tail = parser.flush()
                if tail is not None:
                    yield tail
        except httpx.ReadTimeout as exc:
            raise TimeoutError("SSE stream exceeded timeout_s") from exc

    async def wait(
        self,
        execution_id: str,
        *,
        poll_interval_s: float = 0.5,
        timeout_s: float = 300.0,
        conversation_session_id: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Poll ``get_run`` until the execution reaches a terminal status."""
        deadline = time.monotonic() + max(0.1, float(timeout_s))
        sleep_s = max(0.05, float(poll_interval_s))
        while True:
            payload = await self.get_run(
                execution_id,
                conversation_session_id=conversation_session_id,
                traceparent=traceparent,
            )
            if _extract_status(payload) in _TERMINAL_STATUSES:
                return payload
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Execution {execution_id} did not finish within {timeout_s:.1f}s")
            await asyncio.sleep(min(sleep_s, remaining))

    async def register_webhook(
        self,
        url: str,
        *,
        event_types: Sequence[str] | None = None,
        workspace_id: str = "default",
        secret: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Register an outbound webhook subscription via ``POST /api/webhooks``."""
        body: dict[str, Any] = {
            "url": url,
            "workspace_id": workspace_id,
        }
        if event_types is not None:
            body["event_types"] = list(event_types)
        if secret is not None:
            body["secret"] = secret
        return await self._request_json(
            "POST", "/api/webhooks", json_body=body, traceparent=traceparent,
        )


class RunClient:
    """Synchronous headless HTTP/SSE client for OpenProgram runs and workflows."""

    def __init__(
        self,
        *,
        url: str | None = None,
        token: str | None = None,
        start: bool = True,
        timeout_s: float = 30.0,
        stream_timeout_s: float = 300.0,
    ) -> None:
        self._url = url
        self._token = token
        self._start = start
        self._timeout_s = float(timeout_s)
        self._stream_timeout_s = float(stream_timeout_s)
        self._endpoint: Endpoint | None = None
        self._http: httpx.Client | None = None

    def __enter__(self) -> RunClient:
        self._ensure_client()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _ensure_client(self) -> tuple[Endpoint, httpx.Client]:
        if self._endpoint is None:
            self._endpoint = resolve_endpoint(self._url, self._token, start=self._start)
        if self._http is None or self._http.is_closed:
            self._http = httpx.Client(
                base_url=self._endpoint.origin,
                timeout=httpx.Timeout(self._timeout_s, connect=10.0),
                trust_env=False,
                follow_redirects=False,
            )
        return self._endpoint, self._http

    def close(self) -> None:
        """Close the underlying synchronous HTTP client."""
        if self._http is not None and not self._http.is_closed:
            self._http.close()
        self._http = None

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | Sequence[tuple[str, str]] | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        endpoint, client = self._ensure_client()
        headers = _build_headers(endpoint.token, traceparent=traceparent)
        resp = client.request(
            method,
            path,
            headers=headers,
            json=json_body,
            params=params,
        )
        return _parse_json_response(resp)

    def start_function_run(
        self,
        name: str,
        *,
        kwargs: dict[str, Any] | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        response_format: dict[str, Any] | None = None,
        client_request_id: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Invoke a registered Agent method headless via ``POST /api/function/{name}``."""
        body: dict[str, Any] = {"kwargs": dict(kwargs or {})}
        if session_id is not None:
            body["session_id"] = session_id
        if project_id is not None:
            body["project_id"] = project_id
        if response_format is not None:
            body["response_format"] = response_format
        if client_request_id is not None:
            body["client_request_id"] = client_request_id
        quoted = urllib.parse.quote(name, safe="")
        return self._request_json(
            "POST", f"/api/function/{quoted}", json_body=body, traceparent=traceparent,
        )

    def start_workflow_run(
        self,
        name: str,
        *,
        input_data: dict[str, Any] | None = None,
        session_id: str | None = None,
        workspace_id: str | None = None,
        execution_id: str | None = None,
        max_concurrency: int | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Start a workflow execution via ``POST /api/workflows/{name}/run``."""
        body: dict[str, Any] = {}
        if input_data is not None:
            body["input_data"] = dict(input_data)
        if session_id is not None:
            body["session_id"] = session_id
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        if execution_id is not None:
            body["execution_id"] = execution_id
        if max_concurrency is not None:
            body["max_concurrency"] = int(max_concurrency)
        quoted = urllib.parse.quote(name, safe="")
        return self._request_json(
            "POST", f"/api/workflows/{quoted}/run", json_body=body, traceparent=traceparent,
        )

    def start_run(
        self,
        *,
        function: str | None = None,
        workflow: str | None = None,
        kwargs: dict[str, Any] | None = None,
        input_data: dict[str, Any] | None = None,
        session_id: str | None = None,
        project_id: str | None = None,
        workspace_id: str | None = None,
        execution_id: str | None = None,
        max_concurrency: int | None = None,
        response_format: dict[str, Any] | None = None,
        client_request_id: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Start either a workflow run (``workflow=...``) or function run (``function=...``)."""
        if bool(function) == bool(workflow):
            raise ValueError("Specify exactly one of function=... or workflow=...")
        if workflow:
            return self.start_workflow_run(
                workflow,
                input_data=input_data if input_data is not None else kwargs,
                session_id=session_id,
                workspace_id=workspace_id,
                execution_id=execution_id,
                max_concurrency=max_concurrency,
                traceparent=traceparent,
            )
        assert function is not None
        return self.start_function_run(
            function,
            kwargs=kwargs if kwargs is not None else input_data,
            session_id=session_id,
            project_id=project_id,
            response_format=response_format,
            client_request_id=client_request_id,
            traceparent=traceparent,
        )

    def get_run(
        self,
        execution_id: str,
        *,
        conversation_session_id: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Fetch an execution snapshot via ``GET /api/execution/{execution_id}``."""
        quoted = urllib.parse.quote(execution_id, safe="")
        params = (
            {"conversation_session_id": conversation_session_id}
            if conversation_session_id
            else None
        )
        return self._request_json(
            "GET", f"/api/execution/{quoted}", params=params, traceparent=traceparent,
        )

    def get_run_events(
        self,
        execution_id: str,
        *,
        after_sequence: int = 0,
        conversation_session_id: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Fetch execution replay events via ``GET /api/execution/{execution_id}/events``."""
        quoted = urllib.parse.quote(execution_id, safe="")
        params: dict[str, Any] = {"after_sequence": int(after_sequence)}
        if conversation_session_id:
            params["conversation_session_id"] = conversation_session_id
        return self._request_json(
            "GET", f"/api/execution/{quoted}/events", params=params, traceparent=traceparent,
        )

    def cancel_run(
        self,
        execution_id: str,
        *,
        reason: str | None = None,
        workflow: bool = False,
        expected_version: int = 0,
        command_id: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Cancel a workflow or execution run."""
        if workflow:
            quoted = urllib.parse.quote(execution_id, safe="")
            body = {"reason": reason} if reason else {}
            return self._request_json(
                "POST", f"/api/workflows/runs/{quoted}/cancel", json_body=body, traceparent=traceparent,
            )
        cmd_body = {
            "type": "execution.command",
            "action": "execution.cancel",
            "command_id": command_id or f"sdk_cancel_{uuid.uuid4().hex}",
            "execution_id": execution_id,
            "expected_version": max(0, int(expected_version)),
            "payload": {},
        }
        return self._request_json(
            "POST", "/api/execution/cancel", json_body=cmd_body, traceparent=traceparent,
        )

    def send_signal(
        self,
        execution_id: str,
        signal_key: str,
        *,
        payload: Any = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Deliver a durable workflow/execution signal via ``POST /api/execution/{id}/signal``."""
        quoted = urllib.parse.quote(execution_id, safe="")
        body: dict[str, Any] = {"signal_key": signal_key}
        if payload is not None:
            body["payload"] = payload
        return self._request_json(
            "POST", f"/api/execution/{quoted}/signal", json_body=body, traceparent=traceparent,
        )

    def stream_events(
        self,
        *,
        session_ids: Sequence[str] | None = None,
        last_event_id: str | int | None = None,
        after_seq: int = 0,
        once: bool = False,
        workflow_run_id: str | None = None,
        timeout_s: float | None = None,
        max_frame_bytes: int = _DEFAULT_MAX_FRAME_BYTES,
        traceparent: str | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Stream SSE events synchronously from ``/api/events/stream`` or workflows stream."""
        endpoint, client = self._ensure_client()
        path, params = _stream_target_and_params(
            session_ids=session_ids,
            after_seq=after_seq,
            once=once,
            workflow_run_id=workflow_run_id,
        )
        extra = {"Last-Event-ID": str(last_event_id)} if last_event_id is not None else None
        headers = _build_headers(
            endpoint.token,
            accept="text/event-stream",
            traceparent=traceparent,
            extra=extra,
        )
        stream_limit = self._stream_timeout_s if timeout_s is None else float(timeout_s)
        deadline = time.monotonic() + stream_limit if stream_limit > 0 else None
        read_timeout = stream_limit if stream_limit > 0 else None
        parser = _SSEBlockParser(max_frame_bytes=max_frame_bytes)
        try:
            with client.stream(
                "GET",
                path,
                headers=headers,
                params=params,
                timeout=httpx.Timeout(None, connect=10.0, read=read_timeout),
            ) as resp:
                if resp.status_code >= 400:
                    body = resp.read()
                    _raise_for_status(resp, body)
                for line in resp.iter_lines():
                    if deadline is not None and time.monotonic() > deadline:
                        raise TimeoutError("SSE stream exceeded timeout_s")
                    frame = parser.feed_line(line)
                    if frame is not None:
                        yield frame
                tail = parser.flush()
                if tail is not None:
                    yield tail
        except httpx.ReadTimeout as exc:
            raise TimeoutError("SSE stream exceeded timeout_s") from exc

    def wait(
        self,
        execution_id: str,
        *,
        poll_interval_s: float = 0.5,
        timeout_s: float = 300.0,
        conversation_session_id: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Poll ``get_run`` until the execution reaches a terminal status."""
        deadline = time.monotonic() + max(0.1, float(timeout_s))
        sleep_s = max(0.05, float(poll_interval_s))
        while True:
            payload = self.get_run(
                execution_id,
                conversation_session_id=conversation_session_id,
                traceparent=traceparent,
            )
            if _extract_status(payload) in _TERMINAL_STATUSES:
                return payload
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"Execution {execution_id} did not finish within {timeout_s:.1f}s")
            time.sleep(min(sleep_s, remaining))

    def register_webhook(
        self,
        url: str,
        *,
        event_types: Sequence[str] | None = None,
        workspace_id: str = "default",
        secret: str | None = None,
        traceparent: str | None = None,
    ) -> dict[str, Any]:
        """Register an outbound webhook subscription via ``POST /api/webhooks``."""
        body: dict[str, Any] = {
            "url": url,
            "workspace_id": workspace_id,
        }
        if event_types is not None:
            body["event_types"] = list(event_types)
        if secret is not None:
            body["secret"] = secret
        return self._request_json(
            "POST", "/api/webhooks", json_body=body, traceparent=traceparent,
        )


__all__ = ["AsyncRunClient", "RunClient"]
