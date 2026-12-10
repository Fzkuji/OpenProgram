"""Layer-2 W3C traceparent and tenant/workspace contextvar propagation helpers."""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import contextvars
import re
import secrets

_TRACE_ID_CV: contextvars.ContextVar[str | None] = contextvars.ContextVar("op_trace_id", default=None)
_SPAN_ID_CV: contextvars.ContextVar[str | None] = contextvars.ContextVar("op_span_id", default=None)
_TENANT_ID_CV: contextvars.ContextVar[str | None] = contextvars.ContextVar("op_tenant_id", default=None)
_WORKSPACE_ID_CV: contextvars.ContextVar[str | None] = contextvars.ContextVar("op_workspace_id", default=None)

_TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")


def parse_traceparent(header: str | None) -> tuple[str, str, str] | None:
    """Validate and parse a W3C ``traceparent`` header into ``(trace_id, span_id, flags)``."""
    if not header or not isinstance(header, str):
        return None
    match = _TRACEPARENT_RE.match(header.strip().lower())
    if not match:
        return None
    trace_id, span_id, flags = match.groups()
    if trace_id == "0" * 32 or span_id == "0" * 16:
        return None
    return trace_id, span_id, flags


def format_traceparent(trace_id: str, span_id: str, flags: str = "01") -> str:
    """Serialize a W3C ``traceparent`` header."""
    return f"00-{trace_id.lower()}-{span_id.lower()}-{flags.lower()}"


@contextmanager
def bind_trace_context(
    *,
    trace_id: str | None = None,
    span_id: str | None = None,
    tenant_id: str | None = None,
    workspace_id: str | None = None,
) -> Iterator[None]:
    """Bind trace/span/tenant/workspace correlation metadata to active contextvars."""
    toks = []
    if trace_id is not None:
        toks.append((_TRACE_ID_CV, _TRACE_ID_CV.set(trace_id)))
    if span_id is not None:
        toks.append((_SPAN_ID_CV, _SPAN_ID_CV.set(span_id)))
    if tenant_id is not None:
        toks.append((_TENANT_ID_CV, _TENANT_ID_CV.set(tenant_id)))
    if workspace_id is not None:
        toks.append((_WORKSPACE_ID_CV, _WORKSPACE_ID_CV.set(workspace_id)))
    try:
        yield
    finally:
        for var, tok in reversed(toks):
            var.reset(tok)


@contextmanager
def new_child_span(
    *,
    tenant_id: str | None = None,
    workspace_id: str | None = None,
) -> Iterator[tuple[str, str]]:
    """Create and bind a child span ID preserving active ``trace_id`` (or minting one)."""
    trace_id = _TRACE_ID_CV.get() or secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    with bind_trace_context(
        trace_id=trace_id,
        span_id=span_id,
        tenant_id=tenant_id,
        workspace_id=workspace_id,
    ):
        yield trace_id, span_id


def current_trace_context() -> dict[str, str]:
    """Return active non-empty trace/tenant/workspace correlation fields."""
    out: dict[str, str] = {}
    if v := _TRACE_ID_CV.get():
        out["trace_id"] = v
    if v := _SPAN_ID_CV.get():
        out["span_id"] = v
    if v := _TENANT_ID_CV.get():
        out["tenant_id"] = v
    if v := _WORKSPACE_ID_CV.get():
        out["workspace_id"] = v
    return out


def current_traceparent() -> str | None:
    """Return active W3C ``traceparent`` string when a valid trace+span is bound."""
    trace_id = _TRACE_ID_CV.get()
    span_id = _SPAN_ID_CV.get()
    if trace_id and span_id:
        return format_traceparent(trace_id, span_id)
    return None


__all__ = [
    "bind_trace_context",
    "current_trace_context",
    "current_traceparent",
    "format_traceparent",
    "new_child_span",
    "parse_traceparent",
]
