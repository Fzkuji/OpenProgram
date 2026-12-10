"""Client-side MCP 2025-11-25 Elicitation (Form Mode & URL Mode) handler and pending registry."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
import logging
import os
import secrets
import threading
import time
from typing import Any, Awaitable, Callable

from jsonschema import Draft202012Validator
from jsonschema import ValidationError as JsonSchemaValidationError

_log = logging.getLogger(__name__)
_DEFAULT_ELICITATION_TIMEOUT_S = 120.0
_MAX_PENDING_ELICITATIONS = 256
_MAX_ELICITATION_TTL_S = 600.0
_ALLOWED_ACTIONS = frozenset({"accept", "decline", "cancel"})

ElicitationAutoHandler = Callable[[str, str, dict[str, Any] | None, str | None], Awaitable[dict[str, Any] | None] | dict[str, Any] | None]


@dataclass
class PendingElicitation:
    elicitation_id: str
    mode: str  # "form" | "url"
    message: str
    requested_schema: dict[str, Any] | None
    url: str | None
    workspace_id: str | None
    created_at: float
    loop: asyncio.AbstractEventLoop | None = None
    future: asyncio.Future[dict[str, Any]] | None = None
    status: str = "pending"
    result: dict[str, Any] | None = field(default=None)

    def to_public_dict(self) -> dict[str, Any]:
        doc: dict[str, Any] = {
            "elicitation_id": self.elicitation_id,
            "mode": self.mode,
            "message": self.message,
            "status": self.status,
            "created_at": self.created_at,
            "workspace_id": self.workspace_id,
        }
        if self.requested_schema is not None:
            doc["requested_schema"] = self.requested_schema
        if self.url is not None:
            doc["url"] = self.url
        return doc


class ElicitationRegistry:
    """Thread-safe registry tracking pending client-side MCP elicitation prompts."""

    def __init__(self, *, max_pending: int = _MAX_PENDING_ELICITATIONS) -> None:
        self._lock = threading.Lock()
        self._max_pending = max(1, int(max_pending))
        self._pending: "OrderedDict[str, PendingElicitation]" = OrderedDict()
        self._auto_handler: ElicitationAutoHandler | None = None

    def set_auto_handler(self, handler: ElicitationAutoHandler | None) -> None:
        with self._lock:
            self._auto_handler = handler

    def get_auto_handler(self) -> ElicitationAutoHandler | None:
        with self._lock:
            return self._auto_handler

    def _prune_expired_locked(self, now: float) -> None:
        for eid, item in list(self._pending.items()):
            if (now - item.created_at) >= _MAX_ELICITATION_TTL_S and item.status == "pending":
                item.status = "expired"
                if item.future is not None and not item.future.done() and item.loop is not None:
                    item.loop.call_soon_threadsafe(
                        item.future.set_result, {"action": "cancel"}
                    )
                self._pending.pop(eid, None)

    def create(
        self,
        *,
        mode: str,
        message: str,
        requested_schema: dict[str, Any] | None = None,
        url: str | None = None,
        workspace_id: str | None = None,
        loop: asyncio.AbstractEventLoop | None = None,
        future: asyncio.Future[dict[str, Any]] | None = None,
    ) -> PendingElicitation:
        now = time.time()
        eid = f"elicit_{secrets.token_urlsafe(12)}"
        rec = PendingElicitation(
            elicitation_id=eid,
            mode=mode,
            message=message,
            requested_schema=requested_schema,
            url=url,
            workspace_id=workspace_id,
            created_at=now,
            loop=loop,
            future=future,
        )
        with self._lock:
            self._prune_expired_locked(now)
            self._pending[eid] = rec
            while len(self._pending) > self._max_pending:
                _, evicted = self._pending.popitem(last=False)
                if evicted.future is not None and not evicted.future.done() and evicted.loop is not None:
                    evicted.loop.call_soon_threadsafe(
                        evicted.future.set_result, {"action": "cancel"}
                    )
        return rec

    def list_pending(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        now = time.time()
        with self._lock:
            self._prune_expired_locked(now)
            out: list[dict[str, Any]] = []
            for rec in self._pending.values():
                if rec.status != "pending":
                    continue
                if workspace_id is not None and (rec.workspace_id is None or rec.workspace_id != workspace_id):
                    continue
                out.append(rec.to_public_dict())
            return out

    def resolve(
        self,
        elicitation_id: str,
        action: str,
        *,
        content: dict[str, Any] | None = None,
        workspace_id: str | None = None,
        is_owner: bool = False,
    ) -> tuple[PendingElicitation | None, int, str | None]:
        act = str(action or "").strip().lower()
        if act not in _ALLOWED_ACTIONS:
            return None, 400, f"invalid elicitation action: {action!r}"
        eid = str(elicitation_id or "").strip()
        with self._lock:
            rec = self._pending.get(eid)
            if rec is None:
                return None, 404, "unknown elicitation_id"
            if not is_owner and (rec.workspace_id is None or rec.workspace_id != workspace_id):
                return None, 403, "cross-workspace elicitation access denied"
            if rec.status != "pending":
                return None, 409, f"elicitation already {rec.status}"
            if act == "accept" and rec.mode == "form" and rec.requested_schema is not None:
                payload = content if isinstance(content, dict) else {}
                try:
                    Draft202012Validator(rec.requested_schema).validate(payload)
                except JsonSchemaValidationError as exc:
                    return None, 400, f"content does not satisfy requestedSchema: {exc.message}"
            rec.status = act
            res_doc: dict[str, Any] = {"action": act}
            if act == "accept" and content is not None:
                res_doc["content"] = dict(content) if isinstance(content, dict) else content
            rec.result = res_doc
            self._pending.pop(eid, None)
            if rec.future is not None and not rec.future.done() and rec.loop is not None:
                rec.loop.call_soon_threadsafe(rec.future.set_result, res_doc)
        return rec, 200, None

    def cancel(self, elicitation_id: str) -> None:
        with self._lock:
            rec = self._pending.pop(elicitation_id, None)
            if rec is not None:
                rec.status = "cancelled"
                if rec.future is not None and not rec.future.done() and rec.loop is not None:
                    rec.loop.call_soon_threadsafe(
                        rec.future.set_result, {"action": "cancel"}
                    )


_REGISTRY: ElicitationRegistry | None = None
_REGISTRY_LOCK = threading.Lock()


def get_elicitation_registry() -> ElicitationRegistry:
    global _REGISTRY
    with _REGISTRY_LOCK:
        if _REGISTRY is None:
            _REGISTRY = ElicitationRegistry()
        return _REGISTRY


def reset_elicitation_registry() -> None:
    global _REGISTRY
    with _REGISTRY_LOCK:
        _REGISTRY = None


def register_elicitation_handler(handler: ElicitationAutoHandler | None) -> None:
    """Register a custom async/sync callback handler for incoming MCP elicitations."""
    get_elicitation_registry().set_auto_handler(handler)


def _validate_elicitation_url(raw_url: str) -> str | None:
    from openprogram.host.security.url_policy import URLPolicyError, URLTrustClass, evaluate_url

    url = str(raw_url or "").strip()
    if not url:
        return None
    try:
        decision = evaluate_url(
            "mcp_elicitation",
            "GET",
            url,
            trust_class=URLTrustClass.UNTRUSTED_PUBLIC,
        )
    except URLPolicyError:
        return None
    return decision.normalized_url


async def elicitation_callback(context: Any, params: Any) -> Any:  # noqa: ANN001
    """MCP SDK ``elicitation_callback`` handling Form Mode and SSRF-safe URL Mode."""
    del context
    import inspect
    from mcp import types as mcp_types

    message = str(getattr(params, "message", "") or "").strip()
    requested_schema = getattr(params, "requestedSchema", None)
    raw_url = getattr(params, "url", None)
    mode = "url" if raw_url is not None else "form"

    safe_url: str | None = None
    if mode == "url":
        safe_url = await asyncio.to_thread(_validate_elicitation_url, str(raw_url))
        if safe_url is None:
            _log.warning("MCP URL elicitation blocked unsafe URL: %r", raw_url)
            return mcp_types.ElicitResult(action="decline")

    if mode == "form" and requested_schema is not None:
        try:
            Draft202012Validator.check_schema(requested_schema)
        except Exception as exc:
            _log.warning("MCP Form elicitation has invalid JSON schema: %s", exc)
            return mcp_types.ElicitResult(action="decline")

    reg = get_elicitation_registry()
    handler = reg.get_auto_handler()
    if handler is not None:
        try:
            out = handler(mode, message, requested_schema, safe_url)
            if inspect.isawaitable(out):
                out = await out
            if isinstance(out, dict):
                act = str(out.get("action") or "decline").strip().lower()
                if act not in _ALLOWED_ACTIONS:
                    act = "decline"
                content = out.get("content")
                if act == "accept" and mode == "form" and requested_schema is not None:
                    Draft202012Validator(requested_schema).validate(content if isinstance(content, dict) else {})
                return mcp_types.ElicitResult(action=act, content=content if act == "accept" else None)
        except Exception:
            _log.warning("MCP elicitation auto-handler failed; declining cleanly", exc_info=True)
            return mcp_types.ElicitResult(action="decline")

    ws_id: str | None = None
    try:
        from openprogram.models.usage.context import current_usage_context

        ws_candidate = current_usage_context().workspace_id
        if isinstance(ws_candidate, str) and ws_candidate.strip():
            ws_id = ws_candidate.strip()
    except Exception:
        ws_id = None

    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    rec = reg.create(
        mode=mode,
        message=message,
        requested_schema=requested_schema if isinstance(requested_schema, dict) else None,
        url=safe_url,
        workspace_id=ws_id,
        loop=loop,
        future=fut,
    )
    try:
        from openprogram.runtime.events.bus import get_event_bus, make_event

        get_event_bus().publish(
            make_event(
                "notification.emit",
                payload={
                    "kind": "mcp.elicitation",
                    "elicitation_id": rec.elicitation_id,
                    "mode": mode,
                    "message": message,
                    "requested_schema": rec.requested_schema,
                    "url": rec.url,
                },
            )
        )
    except Exception:
        _log.debug("failed to publish mcp.elicitation notification", exc_info=True)

    raw_timeout = os.environ.get("OPENPROGRAM_MCP_ELICITATION_TIMEOUT_S", str(_DEFAULT_ELICITATION_TIMEOUT_S))
    try:
        timeout_s = max(0.05, min(600.0, float(raw_timeout)))
    except ValueError:
        timeout_s = _DEFAULT_ELICITATION_TIMEOUT_S

    try:
        resolved = await asyncio.wait_for(fut, timeout=timeout_s)
    except asyncio.TimeoutError:
        reg.cancel(rec.elicitation_id)
        return mcp_types.ElicitResult(action="cancel")

    act = str(resolved.get("action") or "cancel")
    content = resolved.get("content") if act == "accept" else None
    return mcp_types.ElicitResult(action=act, content=content)


__all__ = [
    "ElicitationRegistry",
    "PendingElicitation",
    "elicitation_callback",
    "get_elicitation_registry",
    "register_elicitation_handler",
    "reset_elicitation_registry",
]
