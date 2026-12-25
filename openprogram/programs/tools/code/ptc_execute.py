"""ptc_execute — programmatic tool calling inside an isolated Python interpreter."""
from __future__ import annotations

import asyncio
import json
import logging
import sys
from types import SimpleNamespace
from typing import Any

from openprogram.host.sandbox import code_isolation
from openprogram.host._platform.filesystem import drive_path
from openprogram.programs._host.runtime import ToolReturn, _allowed_tool_names, all_tools, function
from openprogram.runtime.ptc import PTCToolBroker, run_ptc_code
from openprogram.runtime.ptc.protocol import MAX_BATCH_CONCURRENCY, MAX_OPS, MEMORY_LIMIT_MB
from openprogram.runtime.tool_calls.call import current_call
from openprogram.state.store.snapshot.checkpoint.helpers import prepare_bash_checkpoint, prepared_in_thread, record_bash_mutations
from openprogram.state.worktree.context import current_worktree_path

_log = logging.getLogger(__name__)


def _coerce_permission_rules(raw: Any) -> Any:
    """Convert serialized allow/deny/ask rules dict into ``PermissionRules``."""
    from openprogram.runtime.permissions.modes import PermissionRules

    if isinstance(raw, PermissionRules):
        return raw
    if isinstance(raw, dict):
        return PermissionRules(
            allow=[str(x) for x in (raw.get("allow") or ()) if isinstance(x, str)],
            deny=[str(x) for x in (raw.get("deny") or ()) if isinstance(x, str)],
            ask=[str(x) for x in (raw.get("ask") or ()) if isinstance(x, str)],
        )
    return PermissionRules()


def _request_namespace(raw: dict[str, Any]) -> SimpleNamespace:
    """Build a permission-compatible namespace from stored turn/job payload dict."""
    data = dict(raw)
    data.setdefault("source", "web")
    data.setdefault("authority_tier", None)
    data.setdefault("interaction", "interactive")
    data.setdefault("session_id", "")
    data.setdefault("principal_id", None)
    data.setdefault("permission_mode", None)
    data["permission_rules"] = _coerce_permission_rules(data.get("permission_rules"))
    data.setdefault("tools_override", None)
    data.setdefault("additional_working_dirs", [])
    return SimpleNamespace(**data)


def _resolve_active_permission_request() -> Any:
    """Resolve the active turn's live PermissionRequest, or None when outside a turn."""
    try:
        from openprogram.runtime.agent.turns.request import get_turn_request
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.permissions.approvals.lifecycle import current_permission_request
        from openprogram.runtime.permissions.session_facts import facts

        live_req = get_turn_request()
        if live_req is not None:
            return current_permission_request(live_req)

        exec_id = facts().current_execution_id()
        if not exec_id:
            return None
        store = default_store()
        payload = store.get_agent_turn_input(exec_id)
        if payload and isinstance(payload.get("request"), dict):
            return current_permission_request(_request_namespace(payload["request"]))
        job_payload = store.get_job_agent_input(exec_id)
        if job_payload and isinstance(job_payload.get("turn_request"), dict):
            return current_permission_request(_request_namespace(job_payload["turn_request"]))
    except Exception:
        _log.warning("no permission request for this code: every call it makes is refused", exc_info=True)
    return None


def _active_turn_tool_allowlist(req: Any = None) -> set[str] | None:
    """Intersect active turn allowlist and ``tools_override`` when bound."""
    turn_allowed = _allowed_tool_names.get()
    resolved: set[str] | None = (
        {str(n) for n in turn_allowed if str(n) != "ptc_execute"}
        if turn_allowed is not None
        else None
    )
    override = getattr(req, "tools_override", None) if req is not None else None
    if isinstance(override, (list, tuple, set, frozenset)):
        override_set = {str(n) for n in override if str(n) != "ptc_execute"}
        resolved = override_set if resolved is None else (resolved & override_set)
    return resolved


def _build_ptc_tools_map(
    allowed_tools: list[str] | None = None,
    *,
    active_req: Any = None,
) -> dict[str, Any]:
    """The tools the code may call, by name: those of the Agent that runs it, or fewer.

    They are the very tools that Agent calls, with everything its turn put
    around them (approval, what is switched off, what a read is checked for).
    Code run outside an Agent's call, as from the Functions panel, gets the
    registered tools the request allows.
    """
    running = current_call()
    if running is not None:
        tools, allow_set = running.tools, None
    else:
        tools, allow_set = all_tools(), _active_turn_tool_allowlist(active_req)
    if allowed_tools is not None:
        asked = {str(n) for n in allowed_tools}
        allow_set = asked if allow_set is None else (asked & allow_set)
    return {tool.name: tool for tool in tools if allow_set is None or tool.name in allow_set}


async def _ptc_execute_impl(
    code: str,
    allowed_tools: list[str] | None = None,
    max_ops: int = MAX_OPS,
    max_concurrency: int = MAX_BATCH_CONCURRENCY,
    timeout_s: float = 30.0,
    cwd: str | None = None,
    *,
    req: Any = None,
    tools_override: dict[str, Any] | None = None,
    allow_unscoped: bool = False,
) -> ToolReturn:
    if not isinstance(code, str) or not code.strip():
        return ToolReturn(text="Error: `code` must be a non-empty Python snippet", is_error=True)

    active_req = req if req is not None else _resolve_active_permission_request()
    tools = (
        dict(tools_override)
        if tools_override is not None
        else _build_ptc_tools_map(allowed_tools, active_req=active_req)
    )
    tools.pop("ptc_execute", None)

    broker = PTCToolBroker(
        tools,
        req=active_req,
        max_ops=max(1, min(int(max_ops), MAX_OPS)),
        max_concurrency=max(1, min(int(max_concurrency), MAX_BATCH_CONCURRENCY)),
        allow_unscoped=bool(allow_unscoped),
    )
    # The code writes in ``cwd``, and without a sandbox wherever the user can: in the project too.
    folder = current_worktree_path() or drive_path(cwd)
    before = await prepared_in_thread(
        prepare_bash_checkpoint, folder, worktree=current_worktree_path(), tool="ptc_execute")
    try:
        res = await run_ptc_code(
            code,
            broker=broker,
            cwd=drive_path(cwd),
            timeout_s=max(1.0, min(float(timeout_s), 300.0)),
        )
    finally:
        await asyncio.to_thread(record_bash_mutations, folder, before, tool="ptc_execute")
    summary = {
        "ok": res.ok,
        "stdout": res.stdout,
        "stderr": res.stderr,
        "return_value": res.return_value,
        "tool_calls": res.tool_calls_count,
        "elapsed_ms": round(res.elapsed_ms, 2),
        "error": res.error,
    }
    if res.isolation_mode == "host":
        # No sandbox held the code: it could do whatever the user can.
        summary["isolation_mode"] = res.isolation_mode
    if broker.cut_short:
        summary["stopped_calls"] = broker.cut_short
    return ToolReturn(
        text=json.dumps(summary, ensure_ascii=False, indent=2, default=str),
        is_error=not res.ok,
        json_data=summary,
    )


_DESCRIPTION = (
    "Run Python code that calls your other tools: to loop over many calls, to run several at once, or to "
    "filter long results before you read them. In the code, `await tools.call(name, **arguments)` gives a "
    "dict: `ok` and `text`, or `error` and `message` when the call was refused. "
    "`await tools.batch(calls)` takes a list of `(name, arguments)` pairs, runs them side by side and gives "
    "a list of such dicts. You see only what the code prints or returns. Wait for every call: one that still "
    "runs when the code ends is stopped, and `stopped_calls` names its tool. A call that has to ask the user "
    "is refused: make that one yourself. "
)
_CONFINED = "The code itself has no network and writes only inside `cwd`."
_UNCONFINED = (
    "This computer has no sandbox for the code: it runs with the user's own permissions, so it can use the "
    "network, write anywhere they can and start programs."
)
_WINDOWS_MEMORY = (
    f" It and each program it starts can take {MEMORY_LIMIT_MB} MB of memory; beyond that an allocation fails, in "
    "Python with MemoryError. Start a program that needs more with another tool."
)


def _describe() -> dict[str, Any]:
    """The description that holds on this computer now."""
    if code_isolation() != "host":
        return {"description": _DESCRIPTION + _CONFINED}
    return {"description": _DESCRIPTION + _UNCONFINED + (_WINDOWS_MEMORY if sys.platform == "win32" else "")}


@function(
    name="ptc_execute",
    description=_describe()["description"],
    describe=_describe,
    toolset=["core"],
    unsafe_in=["plan"],
    path_params={"cwd": "dir"},
)
async def ptc_execute(
    code: str,
    allowed_tools: list[str] | None = None,
    max_ops: int = MAX_OPS,
    max_concurrency: int = MAX_BATCH_CONCURRENCY,
    timeout_s: float = 30.0,
    cwd: str | None = None,
) -> ToolReturn:
    """Run programmatic tool-calling Python code via :class:`PTCToolBroker`.

    Args:
        code: Python source. `await` and `return` work at its top level.
        allowed_tools: Names of the tools the code may call. Default: all of yours.
        max_ops: Most calls the code may make. Default and limit: 100.
        max_concurrency: Most calls that run at the same time. Default and limit: 8.
        timeout_s: Seconds until the code is ended. Default: 30, limit: 300.
        cwd: Directory the code runs in. In a sandbox it may write there, by default to the temporary directory.
    """
    return await _ptc_execute_impl(
        code,
        allowed_tools=allowed_tools,
        max_ops=max_ops,
        max_concurrency=max_concurrency,
        timeout_s=timeout_s,
        cwd=cwd,
    )


__all__ = ["_ptc_execute_impl", "ptc_execute"]
