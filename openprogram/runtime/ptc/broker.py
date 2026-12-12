"""Fail-closed async broker bridging sandboxed PTC code to authorized AgentTools."""
from __future__ import annotations

import asyncio
import contextvars
import logging
import uuid
from typing import Any, Iterable, Mapping

from openprogram.runtime.events import make_event
from openprogram.runtime.events.tool_gate import decide_tool_gate_detail_async
from openprogram.runtime.ptc.protocol import MAX_BATCH_CONCURRENCY, MAX_OPS, MAX_OUTPUT_BYTES

_log = logging.getLogger(__name__)


class PTCToolError(RuntimeError):
    """Raised or returned when a programmatic tool call is refused or invalid."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _extract_result_payload(result: Any) -> dict[str, Any]:
    text = "".join(
        c.text for c in (getattr(result, "content", None) or [])
        if hasattr(c, "text") and isinstance(c.text, str)
    )
    if len(text.encode("utf-8", errors="replace")) > MAX_OUTPUT_BYTES:
        encoded = text.encode("utf-8", errors="replace")[:MAX_OUTPUT_BYTES]
        text = encoded.decode("utf-8", errors="ignore") + "\n...(truncated)"
    details = getattr(result, "details", None)
    safe_details = details if isinstance(details, dict) else {}
    return {
        "ok": not bool(getattr(result, "is_error", False)),
        "is_error": bool(getattr(result, "is_error", False)),
        "text": text,
        "details": safe_details,
    }


def _current_session_id(req: Any) -> str | None:
    sid = getattr(req, "session_id", None) if req is not None else None
    if sid:
        return str(sid)
    try:
        from openprogram.state.facts.execution import current_session_id

        return current_session_id()
    except Exception:
        return None


class PTCToolBroker:
    """Executes single and batched programmatic tool calls with fail-closed policy enforcement."""

    def __init__(
        self,
        tools: Mapping[str, Any],
        *,
        req: Any = None,
        max_ops: int = MAX_OPS,
        max_concurrency: int = MAX_BATCH_CONCURRENCY,
        allow_unscoped: bool = False,
    ) -> None:
        self._tools = dict(tools)
        self._req = req
        self._max_ops = max(1, int(max_ops))
        self._max_concurrency = max(1, int(max_concurrency))
        self._allow_unscoped = bool(allow_unscoped)
        self._ops_lock = asyncio.Lock()
        self._ops_used = 0
        self._semaphore = asyncio.Semaphore(self._max_concurrency)

    @property
    def ops_used(self) -> int:
        return self._ops_used

    async def _reserve_ops(self, count: int) -> None:
        async with self._ops_lock:
            if self._ops_used + count > self._max_ops:
                raise PTCToolError(
                    "PTC_MAX_OPS_EXCEEDED",
                    f"programmatic tool call limit exceeded ({self._ops_used + count} > {self._max_ops})",
                )
            self._ops_used += count

    def _check_permission(self, tool: Any, args: dict[str, Any]) -> None:
        if self._req is None:
            if self._allow_unscoped:
                return
            raise PTCToolError("PTC_UNSCOPED_DENIED", f"missing permission context for {tool.name}")
        from openprogram.runtime.permissions.policy import permission_decision

        decision = permission_decision(tool, self._req, args)
        if decision.outcome != "allow":
            raise PTCToolError(
                f"PTC_PERMISSION_{decision.code}",
                f"tool {tool.name!r} refused for programmatic call ({decision.outcome}:{decision.code})",
            )

    async def _execute_one(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        tool = self._tools.get(name)
        if tool is None:
            return {"ok": False, "error": "unknown_tool", "message": f"unknown tool: {name}"}
        if arguments is not None and not isinstance(arguments, dict):
            return {
                "ok": False,
                "error": "invalid_arguments",
                "message": f"tool {name!r} requires a dict of arguments, got {type(arguments).__name__}",
            }
        args = dict(arguments) if arguments is not None else {}
        try:
            self._check_permission(tool, args)
        except PTCToolError as exc:
            return {"ok": False, "error": exc.code, "message": exc.message}

        gate_event = make_event("tool.before", "tool", {"tool": name, **args})
        deny_reason, _sources = await decide_tool_gate_detail_async(gate_event)
        if deny_reason:
            return {
                "ok": False,
                "error": "PTC_GATE_DENIED",
                "message": deny_reason,
            }

        call_id = f"ptc_{uuid.uuid4().hex[:12]}"
        ctx = contextvars.copy_context()
        async with self._semaphore:
            try:
                raw_coro = ctx.run(tool.execute, call_id, args, None, None)
                result = await raw_coro
            except Exception as exc:
                _log.warning("PTC tool %r execution failed", name, exc_info=True)
                return {"ok": False, "error": type(exc).__name__, "message": str(exc)}

        payload = _extract_result_payload(result)
        try:
            from openprogram.runtime.context.prompt_assembly.taint import (
                inspect_tool_output,
                record_taint,
            )

            rec = inspect_tool_output(name, args, payload["text"])
            if rec is not None:
                record_taint(_current_session_id(self._req), rec)
                payload["taint"] = {"trust": rec.trust, "source": rec.source_tool}
        except Exception:
            _log.debug("PTC taint check skipped for %s", name, exc_info=True)
        return payload

    async def call(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        await self._reserve_ops(1)
        return await self._execute_one(name, arguments)

    async def call_batch(
        self,
        calls: Iterable[tuple[str, dict[str, Any] | None]],
    ) -> list[dict[str, Any]]:
        items = list(calls)
        if not items:
            return []
        await self._reserve_ops(len(items))
        tasks = [self._execute_one(name, args) for name, args in items]
        raw_results = await asyncio.gather(*tasks, return_exceptions=True)
        out: list[dict[str, Any]] = []
        for res in raw_results:
            if isinstance(res, BaseException):
                out.append({"ok": False, "error": type(res).__name__, "message": str(res)})
            else:
                out.append(res)
        return out
