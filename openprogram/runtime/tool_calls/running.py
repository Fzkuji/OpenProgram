"""The tool calls in progress, here and on the other workers.

``GET /api/running`` reads both for the Running panel: bash commands, code
runs, sub-agents and whatever else a turn is executing right now.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import json
import logging
import os
import socket
import threading
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from openprogram.models.providers.types import ToolCall

_log = logging.getLogger(__name__)

#: Calls running in this process, by occurrence id.
RUNNING_TOOL_CALLS: dict[str, dict] = {}
RUNNING_TOOL_CALLS_LOCK = threading.Lock()

_CLUSTER_NAMESPACE = "cluster_running_tools"
_CLUSTER_TTL_S = 300.0
_mirror_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=1,
    thread_name_prefix="op-cluster-tools",
)
_BOOT_NONCE = uuid.uuid4().hex[:8]
_worker_id: str | None = None


def _this_worker() -> str:
    global _worker_id
    explicit = os.environ.get("OPENPROGRAM_WORKER_ID", "").strip()
    if explicit:
        return f"{explicit}:{_BOOT_NONCE}"
    if _worker_id is None:
        _worker_id = f"{socket.gethostname()}:{os.getpid()}:{_BOOT_NONCE}"
    return _worker_id


def _shared_with_other_workers() -> bool:
    try:
        from openprogram.state.backend_adapter import distributed_coordination_enabled

        if distributed_coordination_enabled():
            return True
    except Exception:
        _log.debug("distributed coordination probe failed", exc_info=True)
    return os.environ.get("OPENPROGRAM_MULTI_WORKER", "").strip().lower() in {"1", "true", "yes", "on"}


def _mirror_start(occurrence_id: str, record: dict[str, Any]) -> None:
    try:
        from openprogram.state.backend_adapter import get_state_backend_adapter

        payload = {**record, "id": occurrence_id, "worker_id": _this_worker()}
        raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        get_state_backend_adapter().set(_CLUSTER_NAMESPACE, occurrence_id, raw, ttl_s=_CLUSTER_TTL_S)
    except Exception:
        _log.debug("cluster running tool mirror start failed", exc_info=True)


def _mirror_end(occurrence_id: str) -> None:
    try:
        from openprogram.state.backend_adapter import get_state_backend_adapter

        get_state_backend_adapter().delete(_CLUSTER_NAMESPACE, occurrence_id)
    except Exception:
        _log.debug("cluster running tool mirror end failed", exc_info=True)


def list_cluster_running_tool_calls(*, include_local: bool = False) -> list[dict[str, Any]]:
    """Return active tool executions mirrored across cluster workers."""
    if not _shared_with_other_workers():
        return []
    this_worker = _this_worker()
    out: list[dict[str, Any]] = []
    try:
        from openprogram.state.backend_adapter import get_state_backend_adapter

        adapter = get_state_backend_adapter()
        for key in adapter.list_prefix(_CLUSTER_NAMESPACE, ""):
            raw = adapter.get(_CLUSTER_NAMESPACE, key)
            if not raw:
                continue
            try:
                rec = json.loads(raw.decode("utf-8"))
            except Exception:
                continue
            if not isinstance(rec, dict):
                continue
            if not include_local and rec.get("worker_id") == this_worker:
                continue
            out.append(rec)
    except Exception:
        _log.debug("list_cluster_running_tool_calls failed", exc_info=True)
    return out


def label(name: str, args: Any) -> str:
    """Human-readable one-liner for a tool call (UI display only)."""
    if isinstance(args, dict):
        for key in ("description", "command", "prompt", "query", "path"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:200]
    return name


@asynccontextmanager
async def listed(occurrence_id: str, tool_call: ToolCall) -> AsyncIterator[None]:
    """List ``tool_call`` as running while the body runs."""
    from openprogram.runtime.execution.run_control import (
        get_current_execution_id, get_current_session_id,
    )

    try:
        with RUNNING_TOOL_CALLS_LOCK:
            record = {
                "tool_call_id": tool_call.id,
                "tool_name": tool_call.name,
                "label": label(tool_call.name, tool_call.arguments),
                "started_at": time.time(),
                "session_id": get_current_session_id(),
                "execution_id": get_current_execution_id(),
            }
            RUNNING_TOOL_CALLS[occurrence_id] = record
        if _shared_with_other_workers():
            await asyncio.to_thread(_mirror_start, occurrence_id, dict(record))
        yield
    finally:
        with RUNNING_TOOL_CALLS_LOCK:
            RUNNING_TOOL_CALLS.pop(occurrence_id, None)
        if _shared_with_other_workers():
            _mirror_pool.submit(_mirror_end, occurrence_id)
