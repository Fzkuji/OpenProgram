"""
Visualization server — FastAPI + WebSocket for chat + DAG viewing
and interactive chat-style function execution.

Runs in a background thread alongside user code. Streams tree updates to
connected browsers via WebSocket.
"""

from __future__ import annotations

import logging
import asyncio
import contextlib
import json
import os
import sys
import threading
import time
from typing import Any, Callable, Optional

# Names imported only to be read as ``server.<name>`` (``from ... import
# server as state`` / ``_s``) by the sibling Server modules, or patched here by
# tests, carry ``# noqa: F401 -- server namespace, read as server.<name>``.
from openprogram.host._platform.language import Both
from openprogram.runtime.agent.questions import set_ask_user  # noqa: F401 -- server namespace, read as server.<name>

# Stop / cancel primitives live in openprogram.runtime.conversation.run_control
from openprogram.runtime.conversation.run_control import (  # noqa: F401 -- server namespace, read as server.<name>
    is_cancelled as _is_cancelled,
    clear_cancel as _clear_cancel,
)
from openprogram.runtime.execution.run_control import (  # noqa: F401 -- server namespace, read as server.<name>
    set_current_session_id as _set_current_session_id,
    reset_current_session_id as _reset_current_session_id,
)
from openprogram.host.cancellation import Cancelled as _CancelledError  # noqa: F401 -- server namespace, read as server.<name>
from openprogram.runtime.execution.projections.dag import reconcile_interrupted_runs

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Shared state
# ---------------------------------------------------------------------------
_ws_connections: list[Any] = []
_ws_lock = threading.Lock()
_loop: Optional[asyncio.AbstractEventLoop] = None

_LOADED_AT = time.time()


def serving_since() -> float:
    """When this process took the profile over, or loaded this module where nothing takes it over."""
    from openprogram.host.worker.lock import claimed_at

    return claimed_at() or _LOADED_AT


def _budget_webhook_alert_hook(alert: dict[str, Any]) -> None:
    """Enqueue threshold-crossed webhook deliveries when webhook persistence is active."""
    from types import SimpleNamespace
    from openprogram.runtime.events import webhooks as _webhooks
    from openprogram.state.paths import get_state_dir
    from openprogram.state.relational import configured_relational_dialect

    db_exists = (
        _webhooks._DEFAULT_WEBHOOK_STORE is not None
        or configured_relational_dialect() == "postgres"
        or (get_state_dir() / "webhooks" / "webhooks.db").exists()
    )
    if not db_exists:
        return
    try:
        evt = SimpleNamespace(
            type=str(alert.get("event_type") or "budget.threshold_crossed"),
            ts=time.time(),
            origin="budget",
            payload={**alert, "workspace_id": alert.get("tenant_id") or "*"},
        )
        _webhooks.WebhookDispatcher(_webhooks.get_webhook_store()).enqueue_event(evt)
    except Exception:
        logger.debug("budget threshold webhook enqueue failed", exc_info=True)


def _register_budget_webhook_alert_hook() -> None:
    try:
        from openprogram.models.providers.streaming.budget import register_budget_alert_hook

        register_budget_alert_hook(_budget_webhook_alert_hook)
    except Exception:
        logger.debug("failed to register budget webhook alert hook", exc_info=True)


_AUDIT_SIEM_EXECUTOR = None


def _audit_siem_hook(entry: Any) -> None:
    """Publish audit entries to the EventBus and enqueue SIEM/webhook delivery when active."""
    import concurrent.futures
    from types import SimpleNamespace
    from openprogram.runtime.events import webhooks as _webhooks
    from openprogram.runtime.events.bus import emit_safe
    from openprogram.state.paths import get_state_dir
    from openprogram.state.relational import configured_relational_dialect

    payload = entry.to_dict() if hasattr(entry, "to_dict") else {}
    action = str(getattr(entry, "action", "") or "")
    if action.startswith("webhook."):
        return
    try:
        emit_safe("audit.entry", "system", payload)
    except Exception:
        logger.debug("audit EventBus SIEM emit failed", exc_info=True)
    # When install_webhook_bus_bridge() is active, emit_safe already enqueues webhook deliveries.
    if getattr(_webhooks, "_BUS_BRIDGE_UNSUB", None) is not None:
        return
    db_exists = (
        _webhooks._DEFAULT_WEBHOOK_STORE is not None
        or configured_relational_dialect() == "postgres"
        or (get_state_dir() / "webhooks" / "webhooks.db").exists()
    )
    if not db_exists:
        return
    from openprogram.operations.audit_outbox import get_audit_outbox_store

    ev_id = str(getattr(entry, "event_id", "") or "")
    ev_ts = float(getattr(entry, "ts", None) or time.time())

    def _enqueue_and_drain() -> None:
        try:
            outbox = get_audit_outbox_store()
            outbox.enqueue(
                event_id=ev_id,
                event_type="audit.entry",
                event_ts=ev_ts,
                payload=payload,
            )
            outbox.drain_to_webhooks(limit=10)
        except Exception:
            logger.debug("audit SIEM outbox enqueue/drain failed", exc_info=True)

    global _AUDIT_SIEM_EXECUTOR
    if _AUDIT_SIEM_EXECUTOR is None:
        _AUDIT_SIEM_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="op-audit-siem"
        )
    _AUDIT_SIEM_EXECUTOR.submit(_enqueue_and_drain)


def _install_observability_and_siem() -> None:
    """Idempotently wire OpenTelemetry/runtime metrics/trace analytics and audit SIEM hooks."""
    try:
        from openprogram.operations.telemetry import (
            install_runtime_metrics,
            install_telemetry,
            install_trace_analytics,
        )

        install_runtime_metrics()
        install_trace_analytics()
        install_telemetry()
    except Exception:
        logger.debug("telemetry/observability bootstrap failed", exc_info=True)
    try:
        from openprogram.state.audit_chain import register_audit_entry_hook

        register_audit_entry_hook(_audit_siem_hook)
    except Exception:
        logger.debug("failed to register audit SIEM hook", exc_info=True)

# Max session rows sent to the CLI Welcome panel. Catalog data such as
# tools, providers, functions, skills, agents, and channels is sent in full;
# the TUI decides how many rows fit for the current terminal size.
WELCOME_STATS_SESSION_LIMIT = 48

# The open conversations: settings, runtime and last usage of each. Its
# messages, its head and its execution traces are read from the store.
_sessions: dict[str, dict] = {}

# Last (provider, model) the user picked from the chat ModelBadge
# without an attached session — i.e. they picked a model on the
# welcome screen / before opening a chat. Captured globally so the
# next freshly-created conversation can inherit the choice.
# ``None`` until the user has picked at least once.
_user_pinned_provider: Optional[str] = None
_user_pinned_model: Optional[str] = None
_sessions_lock = threading.Lock()

_HEAD_UNSET = object()

from .server_runtime.session_persistence import (  # noqa: F401 -- server namespace, read as server.<name>
    _set_active_head,
    _emit_running_task_event,
    _emit_branch_running_task_event,
    _save_session,
    append_user_message,
    _default_agent_id,
)
from .server_runtime.broadcasts import (  # noqa: F401 -- server namespace, read as server.<name>
    _broadcast,
    _broadcast_to_principal,
    _log,
)
from .server_runtime.session_lifecycle import (  # noqa: F401 -- server namespace, read as server.<name>
    _cleanup_session_resources,
    _deleting_sessions,
    _session_deleted,
    _remove_deleted_session_files,
    _stop_session_work,
    _get_or_create_session,
    _is_run_active,
    _running_branches,
    running_session_ids,
    _tell_stopped,
    _selected_branch,
    _selected_head,
    switch_branch,
    _run_identity,
    reserve_operation,
    repeated_request_refusal,
    reserve_branch_operation,
    reserve_branches_operation,
    release_branches_operation,
    branches_through,
    running_branch_among,
    cancel_operation,
)
from .server_runtime.context_stats import (  # noqa: F401 -- server namespace, read as server.<name>
    _broadcast_context_stats,
    _resolve_context_window,
    _build_context_occupancy,
    _conv_context_window,
    _conv_model,
    session_context_stats,
    refresh_context_stats,
    _broadcast_chat_response,
)
from .server_runtime.websocket_dispatch import (  # noqa: F401 -- server namespace, read as server.<name>
    _send_operation_error,
    _websocket_handler,
    _build_ws_action_registry,
    ActionTable as _ActionTable,
    _valid_uuid_request_id,
    _validate_file_request,
    _handle_ws_command,
)


# Global default providers (used when creating new conversations)
# (Provider state moved to openprogram.interfaces.server.runtime_management)

# Follow-up answer queues — keyed by conversation ID. When a function calls
# ask_user(), the handler puts the question on WebSocket and blocks on this
# queue. The frontend sends the answer back via WebSocket.
_follow_up_queues: dict = {}
_follow_up_lock = threading.Lock()
_FOLLOW_UP_DISCONNECTED = object()

# Every frame that reports whether a session is running carries a
# ``run_seq`` taken before it read that state. Frames reach a client out of
# order (a session load reads the state, then spends a while building the
# transcript while a clear is broadcast), so the client applies a frame only
# if its run_seq is newer than the last one it applied for that session.
# Microsecond wall time keeps the order across worker restarts and stays
# below 2**53, so the client's JSON numbers hold it exactly.
_run_seq_lock = threading.Lock()
_last_run_seq = 0


def _next_run_seq() -> int:
    global _last_run_seq
    with _run_seq_lock:
        _last_run_seq = max(_last_run_seq + 1, time.time_ns() // 1000)
        return _last_run_seq


# ---------------------------------------------------------------------------
# Follow-up context manager — shared by run / edit / any command handler
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Runtime / provider management lives in openprogram.interfaces.server.runtime_management
# ---------------------------------------------------------------------------
from openprogram.interfaces.server import runtime_management
from openprogram.interfaces.server.runtime_management import (  # noqa: F401 -- server namespace, read as server.<name>
    _create_runtime_for_visualizer,
    _detect_default_provider,
    _init_providers,
    _get_session_runtime,
    _switch_runtime,
    _get_provider_info,
)


from openprogram.interfaces.server import persistence as _persist  # noqa: F401 -- server namespace, read as server.<name>


def _get_api_key(env_var: str) -> str:
    """The key a search / speech variable name stands for, from the
    credential store (``services.key_for_env_var``)."""
    from openprogram.models.auth.services import key_for_env_var
    return key_for_env_var(env_var)


def _llm_is_configured(provider_id: str) -> bool:
    """AuthStore-backed configured check for an LLM provider."""
    from openprogram.models.auth.env_api_keys import is_configured
    return is_configured(provider_id)


def _list_providers() -> list[dict]:
    """List available providers and their status."""
    import shutil
    result = []
    def _codex_available() -> bool:
        # The Codex provider needs OAuth credentials, NOT the `codex` CLI
        # binary itself. The binary is only used once for `codex login`,
        # after which OpenProgram reads ~/.codex/auth.json (or the
        # adopted copy in the active OpenProgram profile's auth store)
        # and talks directly to chatgpt.com/backend-api — no proxy, no
        # shell-out to `codex`.
        from pathlib import Path
        if (Path.home() / ".codex" / "auth.json").exists():
            return True
        from openprogram.models.auth.store import get_store
        return get_store().has_credentials("openai-codex")

    checks = [
        # (name, label, available_check, env_keys_for_config_or_None_if_CLI)
        ("openai-codex", "OpenAI Codex", _codex_available, None),
        ("gemini-cli", "Gemini CLI", lambda: shutil.which("gemini") is not None, None),
        ("anthropic", "Anthropic API", lambda: _llm_is_configured("anthropic"), ["ANTHROPIC_API_KEY"]),
        ("openai", "OpenAI API", lambda: _llm_is_configured("openai"), ["OPENAI_API_KEY"]),
        ("gemini", "Gemini API", lambda: _llm_is_configured("google"), ["GOOGLE_API_KEY"]),
    ]
    for name, label, check, env_keys in checks:
        available = check()
        result.append({
            "name": name,
            "label": label,
            "available": available,
            "active": name == runtime_management._default_provider,
            "configurable": env_keys is not None,
            "configured": available if env_keys else None,
            "env_keys": env_keys,
        })
    return result


def _load_agent_session_meta(session_key: str) -> Optional[dict]:
    """Find a channel-bound agent session's meta.json by session_key.

    Walks every agent's sessions/ dir once. Returns the parsed meta
    dict (with channel/account_id/peer/etc.) or None if the session
    key isn't owned by any agent.
    """
    try:
        import json as _json
        from openprogram.runtime.agent_registry import manager as _A
        from openprogram.runtime.agent_registry.manager import sessions_dir
        for agent in _A.list_all():
            meta_p = sessions_dir(agent.id) / session_key / "meta.json"
            if meta_p.exists():
                try:
                    return _json.loads(meta_p.read_text(encoding="utf-8"))
                except Exception:
                    return None
    except Exception:
        return None
    return None


from openprogram.interfaces.server.function_catalog import (  # noqa: F401 -- server namespace, read as server.<name>
    _discover_functions,
    _extract_function_info,
    _load_function,
)


# ---------------------------------------------------------------------------
# Function discovery and loading live in openprogram.interfaces.server.function_catalog.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Conversation management — each conversation is a DAG in SessionDB
# ---------------------------------------------------------------------------


# One wording for every "you can't move HEAD right now" rejection, so
# retry / edit / fn-dispatch / checkout / delete / attach / merge /
# rewind all read identically in the UI.
RUN_ACTIVE_ERROR = Both(
    "a run is currently active in this session — wait for it to finish "
    "or stop it first", "这个对话中有正在进行的运行，请等它结束，或先停止它",
)


# Thinking-effort picker configs + runtime apply helpers live in
# thinking_effort.py. Re-exported here for existing call sites.
from openprogram.runtime.harnesses.thinking_effort import (  # noqa: E402, F401 -- server namespace, read as server.<name>
    apply_thinking_effort as _apply_thinking_effort,
    get_thinking_config_for_model as _get_thinking_config_for_model,
)


from openprogram.runtime.conversation.turn_admission.chat_input import (  # noqa: F401 -- server namespace, read as server.<name>
    parse_chat_input as _parse_chat_input,
)


# ---------------------------------------------------------------------------
# WebSocket handler (module-level to avoid FastAPI closure issues)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# WebSocket command handler (module-level so _websocket_handler can call it)
# ---------------------------------------------------------------------------


# Each action's module loads on its first use (websocket_actions/index.py).
WS_ACTIONS: dict = _ActionTable()  # type: ignore[assignment]

# The Server shows the live sessions, so it is this process's interface link.
from openprogram.runtime import interface_link as _core_interface_link  # noqa: E402
from .server_runtime import interface_link as _interface_link  # noqa: E402

_core_interface_link.register(_interface_link)

# The chat channels and speech the Server serves register their core links
# (``openprogram.runtime.channel_link`` / ``speech_link``) on import.
import openprogram.interfaces.channels  # noqa: E402,F401
import openprogram.interfaces.speech  # noqa: E402,F401

_FILE_REQUEST_ACTIONS = frozenset({
    "project_file_tree", "project_file_search", "project_file_read",
    "project_text_search", "project_file_info", "project_folder_size",
    "project_file_operation_status",
    "project_file_create", "project_file_rename",
    "project_file_copy", "project_file_delete", "project_file_reveal",
    "review_scope", "review_file_diff", "review_revert_hunk", "review_stage",
    "review_agent", "turn_history_state", "revert_turn", "reapply_turn",
    "turn_operation_status",
})
_FILE_MUTATION_ACTIONS = frozenset({
    "project_file_create", "project_file_rename",
    "project_file_copy", "project_file_delete", "revert_turn", "reapply_turn",
    "review_revert_hunk", "review_stage",
})


# ---------------------------------------------------------------------------
# FastAPI app
# ---------------------------------------------------------------------------

def _web_config() -> dict:
    """Return the configured bind host and explicit browser origins."""
    bind_host, allowed_origins = "127.0.0.1", ()
    try:
        from openprogram.state.user.config import read_config
        web = read_config().get("web") or {}
        bind_host = str(web.get("host") or "127.0.0.1")
        raw = web.get("allowed_origins") or ()
        allowed_origins = (
            tuple(str(origin) for origin in raw)
            if isinstance(raw, (list, tuple))
            else ()
        )
    except Exception as e:  # noqa: BLE001 — an unreadable config must not
        _log(f"[web] config unreadable, defaulting to loopback: {e}")
    return {
        "bind_host": bind_host,
        "allowed_origins": allowed_origins,
    }


async def _recover_execution_control() -> None:
    """Recover executions and start applying their events."""
    def _recover_and_start():
        from openprogram.runtime.execution import default_store, recover_execution_startup
        from openprogram.runtime.execution.event_effects import start_event_effects

        result = recover_execution_startup()
        start_event_effects(default_store())
        return result

    result = await asyncio.to_thread(_recover_and_start)
    if result.canonical:
        _log(f"[startup] recovered {len(result.canonical)} canonical execution(s)")


def _start_release_check_sync() -> bool:
    """Start the daily Worker release poll unless managed by Electron or trial mode."""
    if os.environ.get("OPENPROGRAM_DESKTOP_MANAGED_UPDATES") == "1":
        return False
    from openprogram.operations.worker.runner import trial_mode
    if trial_mode():
        return False
    from openprogram.operations.self_update.github_release import availability
    availability.start()
    return True


def register_server_reload_hooks(reloader=None) -> None:
    """Register live server configuration hooks on ``ConfigReloader``."""
    from openprogram.interfaces.server.rate_limit import (
        TenantQuotaPolicy,
        get_default_rate_limiter,
    )
    from openprogram.operations.worker.config_reloader import get_config_reloader

    target_reloader = reloader if reloader is not None else get_config_reloader()

    def _apply_rate_limit_to_limiter(cfg: dict[str, Any], _changed: tuple[str, ...]) -> None:
        rl = cfg.get("rate_limit")
        if rl is None:
            return
        if not isinstance(rl, dict):
            raise ValueError("rate_limit config must be an object")
        parsed: dict[str, int] = {}
        for field_name, default_val, min_val in (
            ("rpm", 6000, 1),
            ("burst", 500, 1),
            ("max_concurrent", 256, 1),
            ("tpm", 0, 0),
        ):
            raw = rl.get(field_name, default_val)
            if isinstance(raw, bool) or not isinstance(raw, int) or raw < min_val:
                raise ValueError(f"rate_limit.{field_name} must be an integer >= {min_val}")
            parsed[field_name] = raw
        get_default_rate_limiter().set_default_policy(TenantQuotaPolicy(**parsed))

    def _follow_machines(_cfg: dict[str, Any], changed: tuple[str, ...]) -> None:
        # The command line edits them in a process of its own: what is open to a computer removed there ends too.
        if any(key.split(".", 1)[0] == "machines" for key in changed):
            from openprogram.interfaces.server.websocket_actions.machines import _machines_changed
            _machines_changed()

    target_reloader.register_hook("rate_limiter", _apply_rate_limit_to_limiter)
    target_reloader.register_hook("machines", _follow_machines)


def _wire_mesh_runtime_handlers(owner_auth: Any) -> None:
    """Wire real local origins and turn execution into the multi-computer MeshCoordinator."""
    try:
        from openprogram.operations.mesh.coordinator import get_mesh_coordinator

        coord = get_mesh_coordinator()
        if owner_auth is not None:
            coord.set_local_routes_provider(
                lambda: [str(o) for o in getattr(owner_auth, "effective_origins", ()) if str(o).strip()]
            )

        async def _execute_owner_turn(
            session_id: str,
            content: str,
            project_id: str | None,
            emit_cb: Any | None = None,
        ) -> str:
            from openprogram.runtime.conversation.turn_admission.owner_turn import start_owner_turn
            from openprogram.runtime.permissions.authority import (
                local_owner_authority,
                owner_authority,
                restricted_mesh_peer_authority,
            )

            clean_proj = str(project_id or "").strip()
            if clean_proj and clean_proj != "default":
                if ":" in clean_proj:
                    clean_proj = clean_proj.split(":", 1)[1]
                try:
                    await asyncio.to_thread(_make_in_project, session_id, clean_proj)
                except Exception:
                    logger.debug("mesh turn project bind skipped for %s", session_id, exc_info=True)

            loop = asyncio.get_running_loop()
            done_fut: asyncio.Future[str] = loop.create_future()
            ev_q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=2048)

            def _map_event(frame: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
                ftype = str(frame.get("type") or "").strip().lower()
                data = frame.get("data") if isinstance(frame.get("data"), dict) else {}
                if ftype in {"stream_chunk", "assistant_delta", "delta"}:
                    txt = str(data.get("text") or data.get("content") or frame.get("content") or "")
                    return ("delta", {"text": txt}) if txt else None
                if ftype in {"thinking_chunk", "thinking"}:
                    txt = str(data.get("text") or data.get("thinking") or "")
                    return ("thinking", {"text": txt}) if txt else None
                if ftype in {"tool_use", "tool_start"}:
                    return ("tool_start", dict(data))
                if ftype in {"tool_result", "tool_end"}:
                    return ("tool_end", dict(data))
                if ftype in {"file_diff", "diff"}:
                    return ("diff", dict(data))
                if ftype in {"approval_request", "ask_user", "wait"}:
                    return ("wait", dict(data))
                return None

            def _on_event(frame: dict[str, Any]) -> None:
                if emit_cb is None or not isinstance(frame, dict):
                    return
                mapped = _map_event(frame)
                if mapped is None:
                    return
                try:
                    loop.call_soon_threadsafe(ev_q.put_nowait, {"kind": mapped[0], "payload": mapped[1]})
                except RuntimeError:
                    logger.debug("mesh stream event queue closed")

            def _on_done(result: Any) -> None:
                txt = str(getattr(result, "text", "") or getattr(result, "output_text", "") or result or "")
                try:
                    if not done_fut.done():
                        loop.call_soon_threadsafe(done_fut.set_result, txt)
                    loop.call_soon_threadsafe(ev_q.put_nowait, None)
                except RuntimeError:
                    logger.debug("mesh turn done loop closed")

            pid = getattr(owner_auth, "owner_principal_id", None) if owner_auth is not None else None
            # A paired computer that may not act as the owner here gets its own authority.
            auth_payload = restricted_mesh_peer_authority() or (
                owner_authority(pid) if pid else local_owner_authority()
            )
            start_owner_turn(
                session_id,
                "default",
                content,
                name="mesh-remote-turn",
                on_done=_on_done,
                on_event=_on_event if emit_cb is not None else None,
                source="mesh",
                authority=auth_payload,
                unattended=True,
                notify_on_pause=True,
            )
            if emit_cb is not None:
                while True:
                    item = await asyncio.wait_for(ev_q.get(), timeout=120.0)
                    if item is None:
                        break
                    await emit_cb(item["kind"], item["payload"])
            return await asyncio.wait_for(done_fut, timeout=120.0)

        async def _runtime_mesh_turn(session_id: str, content: str, project_id: str | None) -> str:
            return await _execute_owner_turn(session_id, content, project_id, None)

        async def _runtime_mesh_stream_turn(
            session_id: str,
            content: str,
            project_id: str | None,
            emit_cb: Any,
        ) -> str:
            return await _execute_owner_turn(session_id, content, project_id, emit_cb)

        coord.set_local_handler(_runtime_mesh_turn)
        coord.set_local_stream_handler(_runtime_mesh_stream_turn)
        try:
            from openprogram.state.store.session.session_store import shared as _ss_shared

            if _ss_shared._default_store is not None:
                coord.set_session_store(_ss_shared._default_store)
            else:
                coord.set_session_store(_ss_shared.default_store())
        except Exception:
            logger.debug("mesh session_store wiring skipped", exc_info=True)
        # The relay RPC channel is attached when the mesh transport starts
        # (operations/mesh/transport.py): it loads the end-to-end encryption.
    except Exception:
        logger.debug("mesh runtime handler wiring skipped", exc_info=True)


def _mesh_transport():
    """The mesh's connections: opened while a computer is paired or being paired, and only then."""
    from openprogram.operations.mesh import transport

    def name_dispatcher() -> None:
        # Peers' WebSocket actions reach this Worker through relay RPC; its
        # dispatcher is named before the relay starts.
        with contextlib.suppress(Exception):
            from openprogram.interfaces.server.remote_machines.mesh_bridge import install_mesh_ws_action_dispatcher

            install_mesh_ws_action_dispatcher()

    def synchronise(running: bool) -> None:
        from openprogram.operations.worker.control_plane_daemons import mesh_transport_changed

        mesh_transport_changed(running)

    mesh = transport.MeshTransport(before_start=name_dispatcher, synchronise=synchronise)
    transport.install(mesh)
    return mesh


def _make_in_project(session_id: str, project_id: str) -> None:
    """Make a conversation in a project. Its first turn does so; from then on its project is moved, not named there."""
    from openprogram.runtime.context.session_database import default_db
    from openprogram.state.store.project import project_store

    store = default_db()
    if project_store.get_project(project_id) is not None and not store.is_created(session_id):
        store.create_session(session_id, "main", project_id=project_id)


def create_app(*, owner_auth=None, port: int = 18100):
    """Create the FastAPI application with mandatory owner authentication."""
    from contextlib import asynccontextmanager

    from fastapi import FastAPI

    from openprogram.host._platform.language import use_for_process

    # A Worker started from a terminal serves everybody: each request says its own language.
    use_for_process("")

    async def _capture_loop():
        global _loop
        _loop = asyncio.get_running_loop()

    async def _run_mesh_transport():
        # A page's first screen needs none of the mesh, so the conversations it is waiting for go first.
        from openprogram.interfaces.server.server_runtime import first_page

        mesh = await asyncio.to_thread(_mesh_transport)
        deadline = time.monotonic() + first_page.UNOPENED_SECONDS
        while not first_page.served() and time.monotonic() < deadline:  # noqa: ASYNC110 - a threading.Event set from any thread
            await asyncio.sleep(0.1)
        await mesh.run()

    bus_subscriptions: list[Any] = []

    async def _subscribe_event_bus():
        """webui 降级为总线订阅者（framework-evolution.md 步 4）。

        外部源（job runner / channels / worktree / functions watcher /
        sub_agent）不再 import 本模块的 _broadcast；它们 emit `ws.frame`
        事件，本订阅者把原始帧原样广播给前端——前端零改动。

        订阅在 _capture_loop 之后挂，确保 _broadcast 依赖的 _loop 已就位。
        emit 发生在源所在线程（可能是 worker），_broadcast 内部用
        run_coroutine_threadsafe 跨线程投递，安全。
        """
        try:
            from openprogram.runtime.events import get_event_bus, WS_FRAME_EVENT
            from openprogram.runtime.events.event_log import start_async_writer

            start_async_writer()
            bus = get_event_bus()
            if _loop is not None:
                bus.bind_loop(_loop)

            def _forward(event):
                try:
                    frame = event.payload.get("frame")
                    if frame is not None:
                        _broadcast(frame)
                except Exception:
                    # Bus subscriber: a raise here would reach the emitting
                    # source.
                    logger.debug("ws.frame forward failed", exc_info=True)

            bus_subscriptions.append(bus.subscribe(_forward, types={WS_FRAME_EVENT}))
            # Web Push to the owner's phones: a conversation that needs them,
            # has a reply ready or stopped with an error.
            from openprogram.interfaces.server import web_push

            def _push(event):
                try:
                    web_push.on_frame(event.payload.get("frame") or {})
                except Exception:
                    logger.debug("web push hook failed", exc_info=True)

            bus_subscriptions.append(bus.subscribe(_push, types={WS_FRAME_EVENT}))
        except Exception as e:  # noqa: BLE001
            _log(f"[startup] event-bus WS forwarder failed: {e}")
        if _loop is not None:
            from openprogram.interfaces.server.server_runtime import context_count

            bus_subscriptions.append(context_count.follow(_loop))
        try:
            from openprogram.interfaces.server.transcript import publisher as transcript_publisher
            from openprogram.interfaces.server.ws_delivery import send_to_connection

            transcript_publisher.start(lambda ws, payload: send_to_connection(ws, payload, _loop))
        except Exception as e:  # noqa: BLE001
            _log(f"[startup] transcript publisher failed: {e}")

    async def _reconcile_interrupted_runs():
        """Flip DAG nodes frozen at status='running' (a previous worker
        was killed mid-run) to 'error'. See webui/_exec_dag.py."""
        def _run_legacy_recovery() -> None:
            try:
                n = reconcile_interrupted_runs(left_before=serving_since())
                if n:
                    _log(f"[startup] reconciled {n} interrupted run node(s)")
            except Exception as e:  # noqa: BLE001
                _log(f"[startup] reconcile_interrupted_runs failed: {e}")

        def _restore_channel_aliases() -> None:
            # Chats tied to a channel account before the chip wrote routing
            # aliases get theirs, so the account's messages reach them.
            try:
                from openprogram.interfaces.server.websocket_actions.chat.conversation_channel import (
                    restore_channel_aliases,
                )
                from openprogram.interfaces.server import server as _server
                n = restore_channel_aliases(_server)
                if n:
                    _log(f"[startup] restored {n} channel routing alias(es)")
            except Exception as e:  # noqa: BLE001
                _log(f"[startup] restore_channel_aliases failed: {e}")

        def _put_back_documents() -> None:
            # A save that a crash interrupted leaves its document renamed.
            try:
                from openprogram.state.store.document_history import DocumentHistory
                n = DocumentHistory().put_back_unfinished()
                if n:
                    _log(f"[startup] put back {n} document(s) an unfinished save left moved aside")
            except Exception as e:  # noqa: BLE001
                _log(f"[startup] put_back_unfinished failed: {e}")

        def _spawn() -> None:
            threading.Thread(
                target=_put_back_documents,
                name="openprogram-document-recovery",
                daemon=True,
            ).start()
            threading.Thread(
                target=_run_legacy_recovery,
                name="openprogram-legacy-dag-recovery",
                daemon=True,
            ).start()
            threading.Thread(
                target=_restore_channel_aliases,
                name="openprogram-channel-alias-restore",
                daemon=True,
            ).start()

        await asyncio.to_thread(_spawn)

    mcp_startup_task = None

    def _import_load_mcp_servers():
        from openprogram.extensions.mcp import load_mcp_servers
        return load_mcp_servers

    async def _load_mcp_servers():
        """Spawn every enabled MCP server from ``mcp_servers.json``.

        Each server's ``tools/list`` output is registered as AgentTool
        entries (namespaced ``{server}__{tool}``). Failures are non-
        fatal — a misconfigured server logs and the worker keeps
        booting.
        """
        try:
            load_mcp_servers = await asyncio.to_thread(_import_load_mcp_servers)
            await load_mcp_servers()
        except Exception as e:  # noqa: BLE001
            _log(f"[mcp] startup failed: {type(e).__name__}: {e}")

    async def _start_mcp_servers():
        nonlocal mcp_startup_task
        from openprogram.operations.worker.runner import trial_mode
        if trial_mode():
            return
        mcp_startup_task = asyncio.create_task(
            _load_mcp_servers(), name="openprogram-mcp-startup",
        )

    async def _load_plugins():
        """Load every enabled plugin: its tools, hooks, prompt sections,
        MCP servers and Web modules come back after a restart. A plugin
        that fails stays enabled with its error on the Plugins page."""
        try:
            from openprogram.extensions.plugins import loader as plugin_loader
            from openprogram.host._platform.asyncio import set_worker_loop
            # Named for the Programs (programs/_host/context.py) without
            # loading them: with no plugin enabled nothing here needs them.
            set_worker_loop(asyncio.get_running_loop())
            failures = await asyncio.to_thread(plugin_loader.load_enabled)
            for name, error in failures.items():
                _log(f"[plugins] {name} failed to load: {error}")
        except Exception as e:  # noqa: BLE001
            _log(f"[plugins] startup failed: {type(e).__name__}: {e}")

    async def _retire_agent_workspace_files():
        """Per-agent AGENTS.md / SOUL.md / USER.md / TOOLS.md are no longer
        read: untouched templates go, edited ones move into system_prompt."""
        try:
            def _run():
                from openprogram.runtime.agent_registry.workspace import retire_all
                retire_all()

            await asyncio.to_thread(_run)
        except Exception as e:  # noqa: BLE001
            _log(f"[agents] retiring workspace files failed: {type(e).__name__}: {e}")

    async def _start_skills_watcher():
        """Watch the five skill source directories and push ``skills:changed``
        to all connected WS clients whenever a SKILL.md file is added, edited
        or removed. Falls back to 5-second polling if ``watchdog`` isn't
        installed."""
        try:
            def _broadcast_changed():
                # 事件层 tap（B 类：技能文件变了）。放 _broadcast 之前——
                # watcher 线程里 _broadcast 可能抛错被上层吞掉，emit 先行。
                from openprogram.runtime.events import emit_safe
                emit_safe("skills.changed", "system")
                _broadcast(json.dumps({"type": "skills:changed"}))

            def _run():
                from openprogram.extensions.skills.watcher import start_watcher
                start_watcher(on_change=_broadcast_changed)

            await asyncio.to_thread(_run)
        except Exception as e:  # noqa: BLE001
            _log(f"[skills-watcher] startup failed: {type(e).__name__}: {e}")

    async def _start_plugin_autoupdate():
        """Periodically poll PyPI / npm for newer versions of installed
        plugins. Result is broadcast over WS as ``plugins:update_available``
        so the Plugins UI can badge upgradable rows."""
        from openprogram.operations.worker.runner import trial_mode
        if trial_mode():
            return
        try:
            def _broadcast_updates(payload: dict):
                try:
                    _broadcast(json.dumps({
                        "type": "plugins:update_available",
                        "data": payload,
                    }))
                except Exception:
                    # Watcher thread callback: an exception would die
                    # unobserved.
                    logger.debug(
                        "plugins:update_available broadcast failed", exc_info=True)
                # 事件层 tap（B 类：插件有新版）
                from openprogram.runtime.events import emit_safe
                emit_safe("plugins.update_available", "system",
                          {"count": len(payload or {})})

            def _start_autoupdate():
                from openprogram.extensions.plugins import autoupdate as _au
                _au.register_callback(_broadcast_updates)
                _au.start()

            await asyncio.to_thread(_start_autoupdate)
        except Exception as e:  # noqa: BLE001
            _log(f"[plugin-autoupdate] startup failed: {type(e).__name__}: {e}")

    async def _start_release_check():
        """Remember once a day whether a newer release exists."""
        try:
            await asyncio.to_thread(_start_release_check_sync)
        except Exception as e:  # noqa: BLE001
            _log(f"[release-check] startup failed: {type(e).__name__}: {e}")

    async def _stop_mcp_servers():
        if mcp_startup_task is not None:
            if not mcp_startup_task.done():
                mcp_startup_task.cancel()
            try:
                await mcp_startup_task
            except asyncio.CancelledError:
                pass
        try:
            mcp_http_sessions = getattr(app.state, "mcp_http_sessions", None)
            if mcp_http_sessions is not None:
                await mcp_http_sessions.aclose_all()
        except Exception as e:  # noqa: BLE001
            _log(f"[mcp-http] shutdown failed: {type(e).__name__}: {e}")
        try:
            from openprogram.extensions.mcp import shutdown_mcp_servers
            await shutdown_mcp_servers()
        except Exception as e:  # noqa: BLE001
            _log(f"[mcp] shutdown failed: {type(e).__name__}: {e}")

    async def _stop_execution_event_effects():
        from openprogram.runtime.execution.event_effects import stop_event_effects

        stop_event_effects()

    # Startup runs in listed order, shutdown in reverse — same semantics
    # the eight @app.on_event handlers had before the deprecated API was
    # dropped. _capture_loop MUST stay first: everything downstream that
    # broadcasts depends on the module-global _loop it captures.
    async def _install_builtin_agents():
        # The built-in Agents (Assistant first, as the default) this
        # instance has never installed. The App never runs the CLI setup
        # wizard, so this is where a fresh install gets them.
        from openprogram.runtime.agent_registry.builtin_agents import create_builtin_agents
        try:
            await asyncio.to_thread(create_builtin_agents)
        except Exception:
            logger.warning("built-in Agents were not installed", exc_info=True)

    async def _builtin_agents_recorded() -> bool:
        # Whether this instance has installed built-in Agents before.
        from openprogram.runtime.agent_registry import manager
        try:
            return bool(await asyncio.to_thread(manager.installed_builtins))
        except Exception:
            return False

    # Set as this server stops: the keeper ends with the server it was started for.
    gateway_agents_kept = [threading.Event()]
    wake_gateway_keeper: list[Callable[[], None]] = [lambda: None]

    async def _stop_keeping_gateway_agents():
        gateway_agents_kept[0].set()
        wake_gateway_keeper[0]()

    async def _rewire_gateway_agents():
        # Outside agents connected to the model gateway name its address in
        # their own configs; one the profile's port has moved from is
        # written again (models/gateway/agents/lifecycle.py). From here on a
        # change to the enabled models keeps their model lists and picks in
        # step; only the Worker does, never a CLI command or a migration.
        stopped = gateway_agents_kept[0]

        def _setup_gateway_rewire() -> None:
            from openprogram.operations.worker.runner import trial_mode
            if trial_mode():
                return
            from openprogram.models import part_ports
            from openprogram.models.gateway.agents.lifecycle import catalog_changed, keep_running, wake_keeper
            part_ports.fill("openprogram.models.providers.catalog.enabled_models", catalog_changed=catalog_changed)

            def run():
                try:
                    from openprogram.models.gateway.agents.lifecycle import rewire
                    moved = rewire()
                    if moved:
                        _log(f"[gateway] moved to this address: {', '.join(moved)}")
                except Exception as e:  # noqa: BLE001
                    _log(f"[gateway] rewire failed: {type(e).__name__}: {e}")
                try:
                    from openprogram.models.gateway.agents.cli_follow import reconcile
                    reconcile()
                except Exception as e:  # noqa: BLE001
                    _log(f"[gateway] CLI model follows not restored: {type(e).__name__}: {e}")

            threading.Thread(target=run, daemon=True, name="gateway-rewire").start()
            # connected agents whose wiring lives outside a file: Claude
            # Science's daemon, OpenMausBot's list it writes back over
            wake_gateway_keeper[0] = wake_keeper
            threading.Thread(target=keep_running, args=(stopped,), daemon=True,
                             name="gateway-agents-keep").start()

        await asyncio.to_thread(_setup_gateway_rewire)

    _STARTUP = (
        _capture_loop,
        _subscribe_event_bus,
        _run_mesh_transport,
        _install_builtin_agents,
        _rewire_gateway_agents,
        _recover_execution_control,
        _start_mcp_servers,
        _load_plugins,
        _start_skills_watcher,
        _reconcile_interrupted_runs,
    )
    async def _release_embedded_windows():
        # A window still inside the App goes back to the desktop as it was.
        from openprogram.interfaces.server.websocket_actions.embedded_window import stop_following
        await asyncio.to_thread(stop_following)
        embedding = "openprogram.programs.tools.computer_use.computer_use.desktop.embedding"
        if embedding not in sys.modules:
            return  # never loaded, so no window was taken in: stopping need not load the Programs
        await asyncio.to_thread(sys.modules[embedding].release_all)

    async def _stop_mesh_transport():
        transport = sys.modules.get("openprogram.operations.mesh.transport")
        running = transport.current() if transport is not None else None
        if running is not None:
            transport.install(None)
            await running.stop()

    _app_loop_ref: list[asyncio.AbstractEventLoop | None] = [None]

    async def _stop_distributed_wait_bridge():
        try:
            from openprogram.runtime.execution.store.distributed_wait_bridge import (
                get_distributed_wait_bridge,
            )

            await asyncio.to_thread(get_distributed_wait_bridge().set_command_handler, None)
        except Exception:
            logger.debug("distributed wait bridge shutdown skipped", exc_info=True)
        _app_loop_ref[0] = None

    async def _unsubscribe_event_bus():
        # A server started again in this process would send every frame twice.
        from openprogram.runtime.events.event_log import stop_async_writer

        while bus_subscriptions:
            bus_subscriptions.pop()()
        await asyncio.to_thread(stop_async_writer, 1.0)

    async def _stop_index_refresh():
        from openprogram.operations.utility_host.index_refresh import uninstall
        await asyncio.to_thread(uninstall)

    def _keep_prepared_process(keep: bool) -> None:
        """A Program call leaves a process ready for the next one; there is none before the first."""
        from openprogram.runtime.conversation import prepared_process
        prepared_process.allow() if keep else prepared_process.stop()

    async def _stop_prepared_process():
        await asyncio.to_thread(_keep_prepared_process, False)

    _SHUTDOWN = (
        _unsubscribe_event_bus,
        _stop_keeping_gateway_agents,
        _stop_index_refresh,
        _stop_prepared_process,
        _stop_mcp_servers,
        _stop_execution_event_effects,
        _release_embedded_windows,
        _stop_mesh_transport,
        _stop_distributed_wait_bridge,
    )

    def _install_index_refresh():
        """The Utility host indexes for the searches of this process, from the first one on."""
        from openprogram.operations.utility_host import index_refresh

        from openprogram.runtime.execution.branch_holder import claims

        return index_refresh.install(lambda: {claim.session_id for claim in claims()})

    def _start_list_sender():
        from openprogram.interfaces.server.websocket_actions.session.listing import ListSender

        sender = ListSender()
        sender.start()
        return sender

    async def _timed_hook(hook):
        hook_began = time.monotonic()
        await hook()
        took = time.monotonic() - hook_began
        if took >= 0.05:
            _log(f"[startup] {hook.__name__.lstrip('_')} took {took * 1000:.0f} ms")

    @asynccontextmanager
    async def _lifespan(_app):
        _app_loop_ref[0] = asyncio.get_running_loop()
        gateway_agents_kept[0] = threading.Event()
        from openprogram.interfaces.server.server_runtime import loop_lag
        lag_watch = loop_lag.watch_running_loop()

        def _open_records():
            from openprogram.interfaces.server.server_runtime.thread_sample import watch_sample_requests
            from openprogram.operations.diagnostics import background_passes, performance_log
            return watch_sample_requests(), background_passes, performance_log, performance_log.shared()

        stop_sample_requests, background_passes, _perf_log, performance_lines = await asyncio.to_thread(_open_records)
        lag_watch.record_to(_perf_log.record)
        from openprogram.interfaces.server.server_runtime import collection_pauses
        collection_watch = collection_pauses.watch()
        full_collections = collection_pauses.schedule()
        background_passes.write_regularly(performance_lines)
        from openprogram.host._platform.timer_resolution import use_fine_timer
        use_fine_timer()
        # Requests wait for these, so the log says what a slow start waited on.
        began = time.monotonic()
        await _timed_hook(_capture_loop)
        await _timed_hook(_subscribe_event_bus)
        index_refresh = await asyncio.to_thread(_install_index_refresh)
        list_sender = await asyncio.to_thread(_start_list_sender)

        def _stop_watches() -> None:
            list_sender.close()
            lag_watch.stop()
            collection_watch.stop()
            if full_collections is not None:
                full_collections.stop()
            stop_sample_requests()

        await asyncio.to_thread(_keep_prepared_process, True)
        # Independent thread-offloaded startup hooks run concurrently so
        # startup waits for the max rather than the sum of their delays.
        # A fresh install waits for its built-in Agents, so the first page
        # lists them. An instance that has installed them before only brings
        # untouched copies up to date, which no first request depends on (a
        # change reaches open pages as a roster notice), so it runs after the
        # port is bound.
        builtins_known = await _builtin_agents_recorded()
        try:
            await asyncio.gather(
                *(() if builtins_known else (_timed_hook(_install_builtin_agents),)),
                _timed_hook(_recover_execution_control),
                _timed_hook(_load_plugins),
                _timed_hook(_start_skills_watcher),
            )
        except BaseException:
            _stop_watches()  # no server comes up
            raise
        await _timed_hook(_start_mcp_servers)
        _log(f"[startup] ready after {(time.monotonic() - began) * 1000:.0f} ms of startup steps")
        _server_ready.set()
        from openprogram.runtime.context.token_accounting.tokens import load_encoding
        threading.Thread(target=load_encoding, name="openprogram-tokenizer-load", daemon=True).start()
        from openprogram.interfaces.server.server_runtime import first_page

        checkpoint_stop = asyncio.Event()

        async def _stopping(within: float) -> bool:
            """Let ``within`` seconds pass; True as soon as the server stops."""
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(checkpoint_stop.wait(), timeout=within)
            return checkpoint_stop.is_set()

        async def _after_first_page(unopened: float, settle: float) -> bool:
            """Wait until ``settle`` seconds after a page loaded its conversations, or
            ``unopened`` seconds when none came.

            What nobody is waiting for starts then, so that /healthz, /ws and
            the first conversation do not share the interpreter with it.
            False when the server stops first.
            """
            deadline = time.monotonic() + unopened
            while not first_page.served() and time.monotonic() < deadline:
                if await _stopping(0.25):
                    return False
            return not await _stopping(settle if first_page.served() else 0.0)

        async def _warm_functions() -> None:
            # The function list reads every Program, which loads the whole
            # Programs layer: after the first page, so binding and that page
            # do not wait on it. A page that asks sooner builds it then.
            if await _after_first_page(first_page.FALLBACK_SECONDS, first_page.SETTLE_SECONDS):
                await asyncio.to_thread(_discover_functions)
                if full_collections is not None:
                    full_collections.set_aside()

        async def _deferred_warm():
            if not await _after_first_page(first_page.FALLBACK_SECONDS, first_page.WARM_SETTLE_SECONDS):
                return
            # A stale source checkout would otherwise start its docs build
            # (including Pygments) before the server even binds its port.
            await asyncio.to_thread(_routes_docs._maybe_rebuild)
            await _start_plugin_autoupdate()
            await _start_release_check()
            try:
                from openprogram.models.gateway.attribution import root_paths
                await asyncio.to_thread(root_paths)
            except Exception:  # noqa: BLE001 - best-effort warm-up
                logger.debug("attribution root_paths warm-up failed", exc_info=True)
            try:
                from openprogram.interfaces.server.routes.files.office_assets import office_editor
                # Finding the service waits for the Programs while they load.
                _office = await asyncio.to_thread(office_editor)
                if _office is not None:
                    # Verify the installed Office pack once after startup settles:
                    # it hashes every file, and any earlier request needing the
                    # pack calls _office.load() lazily under its lock.
                    threading.Thread(
                        target=_office.load, daemon=True, name="office-pack-verify",
                    ).start()
            except Exception:  # noqa: BLE001 - best-effort warm-up
                logger.debug("office pack verification warm-up failed", exc_info=True)
            from openprogram.operations.utility_host.service import first_page_served
            await asyncio.to_thread(first_page_served)
            try:
                from openprogram.runtime.harnesses.claude_code.client import _login_dirs
                await asyncio.to_thread(_login_dirs)
            except Exception:  # noqa: BLE001 - best-effort warm-up
                logger.debug("claude_code login_dirs warm-up failed", exc_info=True)
            try:
                from openprogram.runtime.harnesses.models import take_up_kept
                await asyncio.to_thread(take_up_kept)
            except Exception:  # noqa: BLE001 - the first list of agents reads them
                logger.debug("kept agent readings not taken up", exc_info=True)
            from openprogram.interfaces.server.optional_features import update_outdated_later
            update_outdated_later()
            # Freeze long-lived modules imported by background loops, listeners, and deferred warm-up
            # so periodic Gen-2 collections do not keep rescanning them.
            if full_collections is not None:
                full_collections.set_aside()

        mesh_task = asyncio.create_task(_run_mesh_transport())
        rewire_task = asyncio.create_task(_timed_hook(_rewire_gateway_agents))
        reconcile_task = asyncio.create_task(_timed_hook(_reconcile_interrupted_runs))
        warm_task = asyncio.create_task(_deferred_warm())
        functions_task = asyncio.create_task(_warm_functions())
        bg_tasks: list[asyncio.Task[Any]] = [mesh_task, rewire_task, reconcile_task, warm_task, functions_task]
        started_listeners: dict[str, Any] = {}

        async def _start_listeners() -> None:
            """The other ways to reach this Worker, and the machines it reaches, after the first page."""
            if not await _after_first_page(first_page.UNOPENED_SECONDS, first_page.SETTLE_SECONDS):
                return

            def load():
                from openprogram.interfaces.server import lan_listener, wsl_listener
                from openprogram.interfaces.server.remote_machines.links import run_remote_machines
                from openprogram.interfaces.server.routes.identity.remote_access import follow_ways
                from openprogram.state.paths import get_state_dir
                share_listener = None
                if (get_state_dir() / "shares" / "shares.json").is_file():
                    from openprogram.interfaces.server import share_listener
                go_on = None
                arriving = get_state_dir() / "own-computers" / "arriving"
                if arriving.is_dir() and any(arriving.iterdir()):
                    from openprogram.operations.own_computers.arrivals import go_on
                return lan_listener, wsl_listener, run_remote_machines, follow_ways, share_listener, go_on

            lan_listener, wsl_listener, run_remote_machines, follow_ways, share_listener, go_on = (
                await asyncio.to_thread(load))
            if checkpoint_stop.is_set():
                return
            if _app.state.owner_auth is not None:
                await _start_my_devices()
            bg_tasks.append(asyncio.create_task(run_remote_machines(checkpoint_stop)))
            started_listeners["lan"] = lan_listener
            if share_listener is not None:
                # Shared links open again after a restart.
                from openprogram.host._platform.asyncio import run_in_background
                run_in_background(share_listener.apply(port), what="opening the shared links")
            if go_on is not None:
                # A conversation from another computer that was being put together when the last Worker ended.
                from openprogram.host._platform.asyncio import run_in_background

                async def complete_moved_conversations() -> None:
                    await asyncio.to_thread(go_on)

                run_in_background(complete_moved_conversations(), what="completing a moved conversation")
            started_listeners["wsl"] = wsl_listener
            if _app.state.owner_auth is not None:
                # WSL distros under NAT reach the gateway at Windows' address on the WSL network
                wsl_listener.start(_app.state.owner_auth, _app)
                bg_tasks.append(asyncio.create_task(follow_ways(_app, checkpoint_stop)))

        async def _start_my_devices() -> None:
            """Exchange the list of the owner's devices with them, and tell them this computer's addresses."""
            def load():
                from openprogram.interfaces.server import my_devices_exchange
                return my_devices_exchange

            try:
                exchange = await asyncio.to_thread(load)
                exchange.start(_app)
                _app.state.ways_changed = exchange.ways_changed
            except Exception:  # noqa: BLE001 - this computer is still to be reached without it
                logger.exception("could not start the exchange with the owner's other devices")

        def _background_loops() -> list[Any]:
            """The loops no request waits for; each call starts one."""
            from openprogram.interfaces.server.frontend import watch_frontend
            from openprogram.interfaces.server.server_runtime.app_activity import publish as publish_app_activity
            from openprogram.interfaces.server.websocket_actions.session.batch import run_auto_archive_loop
            from openprogram.interfaces.server.websocket_actions.project import _projects_changed
            from openprogram.interfaces.server.websocket_actions.session.listing import broadcast_external_changes
            from openprogram.runtime.conversation.limit_continuation import run_limit_continuations
            from openprogram.runtime.conversation.process_notices import run_exit_notices
            from openprogram.interfaces.server.server_runtime import private_chats
            from openprogram.runtime.harnesses import archive_sync
            from openprogram.runtime.jobs.notices import run_job_notices
            from openprogram.state.memory.checkpoints import run_checkpoints
            from openprogram.state.store.project.discovery import run_discovery
            from openprogram.host._platform.background_passes import follow
            from openprogram.operations.utility_host import conversations
            from openprogram.operations.utility_host.service import follow as follow_in_utility_host
            from openprogram.state.store.session.external_import.live import run as follow_app_conversations, use_process

            use_process(follow_in_utility_host)

            archive_sync.install(
                on_result=lambda sid, state: _broadcast(json.dumps(
                    {"type": "archive_sync_state", "data": {"session_id": sid, **state}}, default=str))
            )

            from openprogram.host._platform import changes as host_changes
            from openprogram.interfaces.server.branch_settings import refresh_mirror
            from openprogram.runtime.harnesses.antigravity import live_sync as antigravity_live_sync
            from openprogram.state.store.session.external_import import bring as external_bring
            from openprogram.state.store.session.session_store.index import ROWS_TOPIC

            def _on_external_settings_changed(session_id: str) -> None:
                refresh_mirror(session_id)
                _broadcast(json.dumps({"type": "agent_settings_changed", "data": {}}))

            def _on_external_row_updated(session_id: str, fields: dict[str, Any]) -> None:
                with _sessions_lock:
                    conv = _sessions.get(session_id)
                    if conv is not None:
                        conv.update(fields)
                host_changes.signal(ROWS_TOPIC, session_id)

            external_bring.install_settings_listener(_on_external_settings_changed)

            return [
                # First: the loops below start turns, and none starts in a private chat of an earlier Worker.
                lambda: follow("private-chats", private_chats.run(checkpoint_stop)),
                lambda: follow("process-exit-notices", run_exit_notices(checkpoint_stop)),
                lambda: follow("job-notices", run_job_notices(checkpoint_stop)),
                lambda: follow("limit-continuations", run_limit_continuations(checkpoint_stop)),
                lambda: follow("memory-checkpoints", run_checkpoints(checkpoint_stop)),
                lambda: follow("project-discovery", run_discovery(checkpoint_stop, _projects_changed)),
                lambda: follow("frontend-watch", watch_frontend(
                    checkpoint_stop,
                    lambda build: _broadcast(json.dumps({"type": "frontend_build", "data": {"id": build}})))),
                lambda: follow("app-conversations", follow_app_conversations(
                    checkpoint_stop, broadcast_external_changes, publish_app_activity,
                    on_projects_changed=_projects_changed,
                    on_tick=lambda: antigravity_live_sync.sync_once(
                        on_session_updated=_on_external_row_updated),
                    tick_seconds=antigravity_live_sync.POLL_SECONDS), "answer"),
                lambda: follow("auto-archive", run_auto_archive_loop(checkpoint_stop)),
                lambda: follow("index-refresh", index_refresh.run(checkpoint_stop)),
                lambda: follow("conversation-records", conversations.run(checkpoint_stop, broadcast_external_changes)),
            ]

        async def _start_background_loops() -> None:
            if not await _after_first_page(first_page.UNOPENED_SECONDS, first_page.SETTLE_SECONDS):
                return
            if builtins_known:
                await _timed_hook(_install_builtin_agents)
            await _timed_hook(_retire_agent_workspace_files)
            for loop in await asyncio.to_thread(_background_loops):
                # One after another: each begins with a pass over its files.
                if await _stopping(0.1):
                    return
                bg_tasks.append(asyncio.create_task(loop()))

        bg_tasks.append(asyncio.create_task(_start_listeners()))
        bg_tasks.append(asyncio.create_task(_start_background_loops()))
        try:
            from openprogram.interfaces.server.routes.settings.system import reset_drain_state

            reset_drain_state()
            yield
        finally:
            from openprogram.interfaces.server.routes.settings.system import get_drain_state

            drain_state = get_drain_state()
            drain_state.begin_drain()
            await drain_state.wait_drained(timeout_s=5.0)
            checkpoint_stop.set()
            if _app.state.owner_auth is not None:
                lan_listener = started_listeners.get("lan")
                wsl_listener = started_listeners.get("wsl")
                if lan_listener is not None:
                    await lan_listener.stop(_app.state.owner_auth)
                if wsl_listener is not None:
                    await wsl_listener.stop(_app.state.owner_auth)
            share_listener = sys.modules.get("openprogram.interfaces.server.share_listener")
            if share_listener is not None:
                await share_listener.stop()
            _stop_watches()
            with _ws_lock:
                active_ws = list(_ws_connections)
            if active_ws:
                await asyncio.gather(
                    *(ws.stop() for ws in active_ws if hasattr(ws, "stop")),
                    return_exceptions=True,
                )
            snapshot = tuple(bg_tasks)
            _done, pending = await asyncio.wait(snapshot, timeout=0.6)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for hook in reversed(_SHUTDOWN):
                try:
                    await asyncio.wait_for(hook(), timeout=0.5)
                except asyncio.TimeoutError:
                    _log(f"[shutdown] {hook.__name__.lstrip('_')} timed out")

    app = FastAPI(
        title="Agentic Visualizer",
        docs_url=None,
        redoc_url=None,
        lifespan=_lifespan,
    )

    from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
    from openprogram.interfaces.server.routes.files.office_assets import office_editor
    if owner_auth is None:
        import secrets
        from openprogram.runtime.permissions.authority import owner_principal_id

        _web_cfg = _web_config()
        owner_auth = OwnerAuthState.from_raw_token(
            secrets.token_bytes(32),
            owner_principal_id=owner_principal_id(),
            bind_host=_web_cfg["bind_host"],
            port=port,
            allowed_origins=_web_cfg["allowed_origins"],
        )
    app.state.owner_auth = owner_auth
    # Registered before OwnerAuthMiddleware so Starlette invokes OwnerAuthMiddleware
    # first and only authenticated requests reach remote HTTP forwarding or rate limiting.
    from openprogram.interfaces.server.remote_machines.http_proxy import RemoteMachineHttpProxyMiddleware
    from openprogram.interfaces.server.rate_limit import (
        RateLimitMiddleware,
        forward_usage_to_default_limiter,
        get_default_rate_limiter,
        trust_tenant_header_from_env,
    )
    from openprogram.operations.telemetry import install_runtime_metrics, register_usage_observer

    install_runtime_metrics()
    limiter = get_default_rate_limiter()
    register_server_reload_hooks()
    app.state.rate_limiter = limiter
    register_usage_observer(forward_usage_to_default_limiter)
    with contextlib.suppress(Exception):
        from openprogram.interfaces.server.owner_auth import multi_worker_enabled
        from openprogram.interfaces.server.server_runtime.broadcasts import (
            get_cross_worker_broadcast_bridge,
            install_cross_worker_broadcast_bridge,
        )
        from openprogram.state.backend_adapter import distributed_coordination_enabled

        if (
            (multi_worker_enabled() or distributed_coordination_enabled())
            and get_cross_worker_broadcast_bridge() is None
        ):
            install_cross_worker_broadcast_bridge()

    from openprogram.interfaces.server.server_runtime.old_conversations import OldConversationMiddleware, still_old
    from openprogram.state.store.record.old_form import StillOld
    app.add_middleware(OldConversationMiddleware)       # a request for another computer does not come this far
    app.add_exception_handler(StillOld, still_old)
    app.add_middleware(RemoteMachineHttpProxyMiddleware)
    app.add_middleware(
        RateLimitMiddleware,
        limiter=limiter,
        exempt_paths=("/healthz", "/readyz", "/api/metrics", "/metrics"),
        trust_tenant_header=trust_tenant_header_from_env(),
    )
    # A page's scripts and styles are answered as soon as the owner check has
    # let them through: no rate limit, forwarding or route applies to them.
    from openprogram.interfaces.server.frontend import PageFileMiddleware
    app.add_middleware(PageFileMiddleware)
    app.add_middleware(
        OwnerAuthMiddleware,
        auth_state=owner_auth,
        office=office_editor,
    )
    # Replies over 100 ms go to the local performance log and Prometheus HTTP metrics.
    from openprogram.interfaces.server.client_language import ClientLanguageMiddleware
    from openprogram.interfaces.server.server_runtime.slow_replies import SlowReplyMiddleware
    from openprogram.interfaces.server.routes.settings.system import InflightDrainMiddleware, get_drain_state

    app.add_middleware(ClientLanguageMiddleware)
    app.add_middleware(SlowReplyMiddleware)
    app.add_middleware(InflightDrainMiddleware, drain_state=get_drain_state())

    # Auth v2 REST + SSE routes. Kept in a dedicated module so server.py
    # doesn't accumulate more authentication state than it already has.
    from openprogram.interfaces.server.routes.identity.credentials import router as _auth_router
    app.include_router(_auth_router)
    from openprogram.interfaces.server.routes.identity.devices import router as _devices_router
    app.include_router(_devices_router)
    from openprogram.interfaces.server.routes.identity.remote_access import router as _remote_access_router
    app.include_router(_remote_access_router)
    from openprogram.interfaces.server.routes.identity.web_push import router as _web_push_router
    app.include_router(_web_push_router)
    from openprogram.interfaces.server.routes.identity.orgs import router as _orgs_router
    app.include_router(_orgs_router)
    from openprogram.interfaces.server.routes.identity.secrets import router as _secrets_router
    app.include_router(_secrets_router)
    from openprogram.interfaces.server.routes.identity.dlp import router as _dlp_router
    app.include_router(_dlp_router)
    from openprogram.interfaces.server.routes.identity.security import router as _security_router
    app.include_router(_security_router)
    from openprogram.interfaces.server.routes.identity.memories import router as _memories_router
    app.include_router(_memories_router)
    from openprogram.interfaces.server.remote_machines.computer_use import router as _paired_computer_use_router
    app.include_router(_paired_computer_use_router)

    # Frontend: the Next.js static export (apps/web/out/) is served by this
    # same process — mount_frontend() is called LAST below so every API
    # route registered here wins over the SPA catch-all.

    # The previous boot-time refresh of `claude_models.json` relied on
    # the now-removed Claude Code CLI runtime to enumerate models. The
    # static catalog shipped with the repo is the source of truth now;
    # update it via `tools/scripts/refresh_claude_models.py` (offline)
    # if Anthropic ships a new model family.

    # No HTML routes — frontend lives in web/ (Next.js on :18100).

    # WebSocket — use Starlette's raw WebSocketRoute to avoid FastAPI routing issues
    from starlette.routing import Mount, WebSocketRoute
    from openprogram.interfaces.server.remote_machines.passage import PREFIX, passage
    # A computer paired with this one, as an address of its own.
    app.routes.insert(0, Mount(PREFIX, app=passage))
    app.routes.insert(0, WebSocketRoute("/ws", _websocket_handler))

    # GET /files/raw — raw project-file bytes (images / downloads) for the
    # files panel. Same _resolve guard as the project_file_* WS actions.
    from fastapi import Depends, Header
    from fastapi.responses import FileResponse, Response as _PlainResponse
    from openprogram.interfaces.server.routes.files.limited_callers import refuse_outside_projects

    @app.get("/files/raw", dependencies=[Depends(refuse_outside_projects)])
    async def _files_raw(project_id: str = "", path: str = "", asked_range: str = Header("", alias="Range")):
        import mimetypes
        from openprogram.host._platform.filesystem import filesystem_path
        from openprogram.interfaces.server.websocket_actions.files import _resolve, remote
        there = await asyncio.to_thread(remote.target, project_id)
        if there is not None:
            return await asyncio.to_thread(remote.raw_response, there, path, asked_range)
        # In a thread: a project whose folder is gone waits for a search of the disk.
        target, error = await asyncio.to_thread(_resolve, project_id, path)
        if target is None:
            status = 403 if error.code == "INVALID_REQUEST" else 404
            return _PlainResponse(error, status_code=status, media_type="text/plain")
        target = filesystem_path(target)
        if not os.path.isfile(target):  # noqa: ASYNC240 - one stat of a local file
            return _PlainResponse("not found", status_code=404, media_type="text/plain")
        # Untrusted repo bytes: never let the browser sniff or execute them.
        headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        }
        guessed = mimetypes.guess_type(target)[0]
        if guessed and guessed.split("/")[0] in {"image", "video", "audio"}:
            # Real type kept so the panel's <img>/<video>/<audio> works; CSP
            # sandbox still neuters the file if opened as a top-level document.
            return FileResponse(target, media_type=guessed, headers=headers)
        if guessed == "application/pdf":
            # Inline, real content-type, and deliberately NO CSP sandbox
            # header: a sandboxed response blocks the browser's built-in
            # PDF viewer. The PDF renders in the browser's isolated
            # viewer, not the page DOM, so sandboxing buys nothing here.
            # No Content-Disposition either — attachment would force a
            # download instead of the <iframe> render.
            return FileResponse(target, media_type=guessed,
                                headers={"X-Content-Type-Options": "nosniff"})
        # Everything else is a download, never rendered by the browser.
        return FileResponse(target, media_type="application/octet-stream",
                            filename=os.path.basename(target), headers=headers)

    # REST endpoints
    # Read-only catalog routes (tree, functions, tokens, programs meta)
    from openprogram.interfaces.server.routes.files import tree as _routes_tree
    _routes_tree.register(app)

    # POST /api/programs/refresh — re-scan agentics/ for newly-installed
    # programs (manual "refresh" button; same core the watcher uses).
    from openprogram.interfaces.server.routes.catalog import programs as _routes_programs
    _routes_programs.register(app)

    # /api/chat/branch, /api/function/{name} — routes.chat
    from openprogram.interfaces.server.routes import chat as _routes_chat
    _routes_chat.register(app)
    from openprogram.interfaces.server.routes import visual_frame as _routes_visual_frame
    _routes_visual_frame.register(app)
    # /mcp-app-frame: the sandboxed page an MCP tool's interactive view runs in.
    from openprogram.interfaces.server.routes import mcp_app_frame as _routes_mcp_app_frame
    _routes_mcp_app_frame.register(app)
    # /api/performance/frames: the page's long animation frames, into the performance log.
    from openprogram.interfaces.server.routes import performance_frames as _routes_performance_frames
    _routes_performance_frames.register(app)
    # /v1/messages (Anthropic) & /v1/files, /v1/batches before /v1/{rest:path} catch-all in openai_compatible.
    from openprogram.interfaces.server.routes import anthropic_compatible as _routes_anthropic
    _routes_anthropic.register(app)
    from openprogram.interfaces.server.routes import openai_files_batches as _routes_openai_files_batches
    _routes_openai_files_batches.register(app)
    # /v1/models, /v1/chat/completions, /v1/responses: an Agent as a model for other tools.
    from openprogram.interfaces.server.routes import openai_compatible as _routes_openai
    _routes_openai.register(app)
    # /gateway/openprogram/…: what another OpenProgram using this one as its
    # provider reads; before /gateway/…, whose last route answers any path.
    from openprogram.interfaces.server.routes import gateway_remote as _routes_gateway_remote
    _routes_gateway_remote.register(app)
    # /gateway/shared/…: a page the user shared, to anyone with its link, and
    # /api/artifacts/share…: the owner's calls for it; before /gateway/….
    from openprogram.interfaces.server.routes import artifact_shares as _routes_artifact_shares
    _routes_artifact_shares.register(app)
    # /gateway/…: Claude Code, Codex and other harnesses on OpenProgram's models.
    from openprogram.interfaces.server.routes import gateway as _routes_gateway
    _routes_gateway.register(app)
    # /api/harnesses/models: the model Codex and Claude Code use outside a chat.
    from openprogram.interfaces.server.routes.settings import harness_models as _routes_harness_models
    _routes_harness_models.register(app)

    # Retry / Edit / Checkout routes live in routes/chat_branches.py — see
    # docs/design/context/overview.md. Keeping them out of this module keeps
    # it under control.
    from openprogram.interfaces.server.routes.chat_branches import router as _chat_router
    app.include_router(_chat_router)

    # Workdir picker, browse, history, canvas — registered from routes.workdir
    from openprogram.interfaces.server.routes.files import workdir as _routes_workdir
    _routes_workdir.register(app)
    from openprogram.interfaces.server.routes import projects as _routes_projects
    _routes_projects.register(app)
    from openprogram.interfaces.server.routes import project_board as _routes_project_board
    _routes_project_board.register(app)
    from openprogram.interfaces.server.routes import project_folder as _routes_project_folder
    _routes_project_folder.register(app)

    # @file mention support — composer search + single-file read.
    from openprogram.interfaces.server.routes.files import file_search as _routes_file_search
    _routes_file_search.register(app)
    from openprogram.interfaces.server.routes.files import archives as _routes_archives
    _routes_archives.register(app)
    from openprogram.interfaces.server.routes.files import file_thumbnail as _routes_file_thumbnail
    _routes_file_thumbnail.register(app)

    # Pause / Resume / Stop — routes.lifecycle
    from openprogram.interfaces.server.routes.execution import lifecycle as _routes_lifecycle
    _routes_lifecycle.register(app)
    from openprogram.interfaces.server.routes.execution import events_stream as _routes_events_stream
    _routes_events_stream.register(app)
    from openprogram.interfaces.server.routes.execution import workflows as _routes_workflows
    _routes_workflows.register(app)
    from openprogram.interfaces.server.routes.execution import swarms as _routes_swarms
    _routes_swarms.register(app)
    from openprogram.interfaces.server.routes.execution import speculative as _routes_speculative
    _routes_speculative.register(app)
    from openprogram.interfaces.server.routes.execution import sandbox_preview as _routes_sandbox_preview
    _routes_sandbox_preview.register(app)
    from openprogram.interfaces.server.routes.execution import web_preview as _routes_web_preview
    _routes_web_preview.register(app)
    from openprogram.interfaces.server.routes.execution import sandboxes as _routes_sandboxes
    _routes_sandboxes.register(app)
    from openprogram.interfaces.server.routes.execution import visual_sessions as _routes_visual_sessions
    _routes_visual_sessions.register(app)
    from openprogram.interfaces.server.routes.execution import collab as _routes_collab
    _routes_collab.register(app)
    from openprogram.interfaces.server.routes.execution import forge as _routes_forge
    _routes_forge.register(app)
    from openprogram.interfaces.server.routes.execution import code_search as _routes_code_search
    _routes_code_search.register(app)
    from openprogram.interfaces.server.routes.execution import evals as _routes_evals
    _routes_evals.register(app)
    from openprogram.interfaces.server.routes.execution import webhooks as _routes_webhooks
    _routes_webhooks.register(app)

    # Activity's second level: a branch's runs and what one run did.
    from openprogram.interfaces.server.routes.execution import activity_runs as _routes_activity_runs
    _routes_activity_runs.register(app)

    # Durable Goal projection and pause/edit/resume/cancel actions.
    from openprogram.interfaces.server.routes.execution import goal as _routes_goal
    _routes_goal.register(app)
    from openprogram.interfaces.server.routes.execution import research as _routes_research
    _routes_research.register(app)
    # The continuation a usage limit's reset starts: read, cancel, continue.
    from openprogram.interfaces.server.routes.execution import limit_continuation as _routes_limit_continuation
    _routes_limit_continuation.register(app)

    # Pending user-input questions list/reply/reject — routes.questions
    # (REST parity for runtime.ask; WS is the live path). Reconnect recovery.
    from openprogram.interfaces.server.routes.execution import questions as _routes_questions
    _routes_questions.register(app)
    from openprogram.interfaces.server.routes.execution import approvals as _routes_approvals
    _routes_approvals.register(app)

    # /api/providers, /api/provider/{name}, /api/models — routes.runtime
    from openprogram.interfaces.server.routes.execution import runtime as _routes_runtime
    _routes_runtime.register(app)

    # /api/harnesses — outside agents (Codex) a conversation can run in.
    from openprogram.interfaces.server.routes.execution import harnesses as _routes_harnesses
    _routes_harnesses.register(app)

    # Model catalog (LobeChat-style settings) — routes.providers
    from openprogram.interfaces.server.routes.identity import providers as _routes_providers
    _routes_providers.register(app)
    from openprogram.interfaces.server.routes.identity import api_keys as _routes_api_keys
    _routes_api_keys.register(app)
    from openprogram.interfaces.server.routes.identity import audit as _routes_audit
    _routes_audit.register(app)
    from openprogram.interfaces.server.routes.identity import compliance as _routes_compliance
    _routes_compliance.register(app)
    from openprogram.interfaces.server.routes.identity import saml as _routes_saml
    _routes_saml.register(app)
    from openprogram.interfaces.server.routes.identity import policies as _routes_policies
    _routes_policies.register(app)
    from openprogram.interfaces.server.routes.identity import quotas as _routes_quotas
    _routes_quotas.register(app)
    from openprogram.interfaces.server.routes.identity import provider_pools as _routes_provider_pools
    _routes_provider_pools.register(app)
    from openprogram.interfaces.server.routes.identity import mesh as _routes_mesh
    _routes_mesh.register(app)
    from openprogram.interfaces.server.routes.identity import mesh_exec as _routes_mesh_exec
    _routes_mesh_exec.register(app)
    from openprogram.interfaces.server.routes.identity import mesh_fabric as _routes_mesh_fabric
    _routes_mesh_fabric.register(app)
    from openprogram.interfaces.server.routes.identity import mesh_compute as _routes_mesh_compute
    _routes_mesh_compute.register(app)
    _wire_mesh_runtime_handlers(owner_auth)
    _register_budget_webhook_alert_hook()
    _install_observability_and_siem()

    from openprogram.interfaces.server.routes.settings import usage as _routes_usage
    _routes_usage.register(app)

    from openprogram.interfaces.server.routes.settings import routing as _routes_routing
    _routes_routing.register(app)
    from openprogram.interfaces.server.routes.settings import analytics as _routes_analytics
    _routes_analytics.register(app)

    # Voice input: speech to text for the composer microphone.
    from openprogram.interfaces.server.routes.settings import voice as _routes_voice
    _routes_voice.register(app)

    # Settings > Backup, and the diagnostic file of a problem report.
    from openprogram.interfaces.server.routes.settings import backups as _routes_backups
    _routes_backups.register(app)
    from openprogram.interfaces.server.routes.settings import storage as _routes_storage
    _routes_storage.register(app)
    from openprogram.interfaces.server.routes.settings import project_snapshots as _routes_project_snapshots
    _routes_project_snapshots.register(app)

    # Settings > Import: the setup of other agents on this computer.
    from openprogram.interfaces.server.routes.settings import app_import as _routes_app_import
    _routes_app_import.register(app)

    # Settings > Devices: the same setup on the person's computers, and conversations that move between them.
    from openprogram.interfaces.server.routes.identity import own_computers as _routes_own_computers
    _routes_own_computers.register(app)

    # Secrets hidden from model providers: the chat's list, Settings > Model Services > Behavior.
    from openprogram.interfaces.server.routes.settings import request_redaction as _routes_request_redaction
    _routes_request_redaction.register(app)

    # GitLab servers and the sign-in at each: Settings > General > Git hosting, the merge request window.
    from openprogram.interfaces.server.routes.settings import git_hosting as _routes_git_hosting
    _routes_git_hosting.register(app)

    # Keyboard shortcuts: the keybindings.json the terminal UI reads too.
    from openprogram.interfaces.server.routes.settings import keybindings as _routes_keybindings
    _routes_keybindings.register(app)

    # The names a window covers while personal information is hidden (interface.hide_personal).
    from openprogram.interfaces.server.routes.settings import interface_view as _routes_interface_view
    _routes_interface_view.register(app)

    # Recording a demonstration: start, stop, narration and screenshots.
    from openprogram.interfaces.server.routes.execution import recordings as _routes_recordings
    _routes_recordings.register(app)

    # Live Control: real-time voice and continuous screen control.
    from openprogram.interfaces.server.routes.execution import live_control as _routes_live_control
    _routes_live_control.register(app)

    # The App's screenshot tool: windows to snap to, and text read off a selection.
    from openprogram.interfaces.server.routes import screenshot as _routes_screenshot
    _routes_screenshot.register(app)

    # Dictation in any program: where the cursor is, the text written there, the selection rewritten.
    from openprogram.interfaces.server.routes import dictation as _routes_dictation
    _routes_dictation.register(app)

    # The App's toolbar for text selected in any program: waits for a selection, translates and explains it.
    from openprogram.interfaces.server.routes import selection as _routes_selection
    _routes_selection.register(app)

    # Streamable HTTP MCP server transport (POST/GET/DELETE /v1/mcp, /api/mcp/http),
    # OAuth 2.1 PRM/AS/DCR/PKCE endpoints, and A2A v0.3/v1.0 agent federation routes.
    # The MCP routes load the MCP SDK on their first request (lazy_routes).
    from openprogram.interfaces.mcp_server import lazy_routes as _mcp_http_routes
    from openprogram.interfaces.mcp_server.oauth21 import register_oauth21_routes
    from openprogram.interfaces.a2a.executor import get_a2a_service, set_a2a_task_handler
    from openprogram.interfaces.a2a.routes import register as register_a2a_routes
    from openprogram.interfaces.a2a.runtime_adapter import build_runtime_a2a_handler

    _mcp_http_routes.register(app)
    register_oauth21_routes(app)
    register_a2a_routes(app)
    with contextlib.suppress(Exception):
        a2a_svc = get_a2a_service()
        if getattr(a2a_svc, "_handler", None) is None:
            set_a2a_task_handler(build_runtime_a2a_handler())

    # Global running-work snapshot for the right-sidebar Running panel.
    from openprogram.interfaces.server.routes.execution import running as _routes_running
    _routes_running.register(app)

    from openprogram.interfaces.server.routes import self_updates as _routes_self_updates
    _routes_self_updates.register(app)

    from openprogram.interfaces.server.routes.settings import versions as _routes_versions
    _routes_versions.register(app)

    from openprogram.interfaces.server.routes.identity import provider_login as _routes_provider_login
    _routes_provider_login.register(app)

    # A provider's credentials (/api/providers/{id}/credentials*) and a
    # conversation's pin (/api/sessions/{id}/credentials).
    from openprogram.interfaces.server.routes.identity import provider_credentials as _routes_credentials
    _routes_credentials.register(app)

    # /api/config GET/POST registered from routes.config
    from openprogram.interfaces.server.routes.settings import config as _routes_config
    _routes_config.register(app)

    # Memory API — routes registered from openprogram.interfaces.server.routes.settings.memory
    from openprogram.interfaces.server.routes.settings import memory as _routes_memory
    _routes_memory.register(app)

    from openprogram.interfaces.server.routes.files import documents as _routes_documents
    _routes_documents.register(app)

    # POST /api/files/upload — files dropped into the file tree
    from openprogram.interfaces.server.routes.files import upload as _routes_upload
    _routes_upload.register(app)

    # Scheduler task CRUD — independent from Memory; tasks may hold read-only
    # MemoryRefs but their lifecycle is owned here.
    from openprogram.interfaces.server.routes.execution import scheduler as _routes_scheduler
    _routes_scheduler.register(app)

    # A conversation's always-on state, open work and routines (Activity panel).
    from openprogram.interfaces.server.routes.execution import conversation_work as _routes_conversation_work
    _routes_conversation_work.register(app)
    # The Agent a conversation uses (composer Agent menu).
    from openprogram.interfaces.server.routes.execution import session_agent as _routes_session_agent
    _routes_session_agent.register(app)

    # Links that open a copy of a conversation or a page: the owner's calls (share_app.py is the visitor's side).
    from openprogram.interfaces.server.routes.files import shares as _routes_shares
    _routes_shares.register(app)
    # /api/sessions/{id}/export — download a session as Markdown, HTML or PDF
    from openprogram.interfaces.server.routes.files import export as _routes_export
    _routes_export.register(app)

    from openprogram.interfaces.server.routes.settings import system as _routes_system
    _routes_system.register(app)

    # Settings > Features: optional downloads and the user's browsers.
    from openprogram.interfaces.server.routes.settings import features as _routes_features
    _routes_features.register(app)

    # /api/agents — agent list (used by settings/channels binding picker)
    from openprogram.interfaces.server.routes.catalog import agents as _routes_agents
    _routes_agents.register(app)

    # /api/channels/{platform}/{account_id}/status — adapter heartbeat
    from openprogram.interfaces.server.routes.settings import channels as _routes_channels
    _routes_channels.register(app)

    # /api/mcp/* — MCP server management (shared by webui / CLI / TUI)
    from openprogram.interfaces.server.routes.catalog import mcp as _routes_mcp
    _routes_mcp.register(app)

    # /api/skills/* — Skills management
    from openprogram.interfaces.server.routes.catalog import skills as _routes_skills
    _routes_skills.register(app)

    # /api/routines/* — saved routines: run, change, schedule, share
    from openprogram.interfaces.server.routes.catalog import routines as _routes_routines
    _routes_routines.register(app)

    # /api/knowledge/* — knowledge collections: their sources, updates, search and use
    from openprogram.interfaces.server.routes.catalog import knowledge as _routes_knowledge
    _routes_knowledge.register(app)

    # /api/playbooks/* — Distilled procedural playbooks & telemetry (Wave 22B)
    from openprogram.interfaces.server.routes.catalog import playbooks as _routes_playbooks
    _routes_playbooks.register(app)

    # /api/plugins/* — Plugins management
    from openprogram.interfaces.server.routes.catalog import plugins as _routes_plugins
    _routes_plugins.register(app)
    from openprogram.interfaces.server.routes.catalog import applications as _routes_applications
    _routes_applications.register(app)
    from openprogram.interfaces.server.routes.control import resources, framework
    resources.register(app)
    framework.register(app)
    from openprogram.interfaces.server.routes.files import office_assets as _routes_office_assets
    _routes_office_assets.register(app)

    # /api/commands/* — Unified slash-command registry (Phase 1)
    from openprogram.interfaces.server.routes.catalog import commands as _routes_commands
    _routes_commands.register(app)

    # /api/project-files — a project's files that give instructions, and the trust in them
    from openprogram.interfaces.server.routes.catalog import project_files as _routes_project_files
    _routes_project_files.register(app)

    # /docs — static design-documentation site (built into docs/_site/)
    from openprogram.interfaces.server.routes import docs as _routes_docs
    _routes_docs.register(app, defer_rebuild=True)

    from openprogram.state.backend_adapter import distributed_coordination_enabled

    if distributed_coordination_enabled():
        from openprogram.runtime.execution.store.distributed_wait_bridge import (
            get_distributed_wait_bridge,
        )

        def _handle_cluster_wait_cmd(cmd: dict[str, Any]) -> dict[str, Any]:
            action = str(cmd.get("action") or "").strip()
            wait_id = str(cmd.get("wait_id") or "").strip()
            payload = cmd.get("payload") if isinstance(cmd.get("payload"), dict) else {}
            actor = cmd.get("actor") if isinstance(cmd.get("actor"), dict) else None
            bound_session = cmd.get("bound_session")
            eff_bound = bound_session if isinstance(bound_session, str) else None
            if action == "decide":
                from openprogram.interfaces.server.routes.execution.approvals import (
                    _wait_allowed_for_actor,
                )
                from openprogram.runtime.execution import default_store
                from openprogram.runtime.execution.waits import DurableWaitStore
                from openprogram.runtime.permissions.approvals.escalation import (
                    get_approval_escalation_router,
                )

                store = default_store()
                wait = DurableWaitStore(store).get_wait(wait_id)
                if wait is None:
                    raise LookupError(f"wait not found: {wait_id}")
                if not _wait_allowed_for_actor(wait, actor, eff_bound, store):
                    raise PermissionError("forbidden")
                return get_approval_escalation_router().resolve_durable_wait(
                    wait_id,
                    decision=str(payload.get("decision") or "").strip().lower(),
                    scope=str(payload.get("scope") or "once").strip().lower(),
                    reason=str(payload.get("reason") or ""),
                    actor=actor,
                    store=store,
                )
            if action in {"wait_answer", "wait_decline"}:
                from openprogram.runtime.execution.control.submission import submit_execution_control

                coro = submit_execution_control(
                    dict(payload),
                    action,
                    actor=actor,
                    bound_session=eff_bound,
                    surface="ws",
                )
                loop = _app_loop_ref[0]
                if loop is not None and not loop.is_closed() and loop.is_running():
                    cmd_res, exec_res = asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=4.5)
                else:
                    cmd_res, exec_res = asyncio.run(coro)
                return {
                    "command": cmd_res.to_dict() if hasattr(cmd_res, "to_dict") else dict(cmd_res),
                    "execution": exec_res.to_dict() if hasattr(exec_res, "to_dict") else dict(exec_res or {}),
                }
            raise ValueError(f"unsupported distributed wait action: {action}")

        get_distributed_wait_bridge().set_command_handler(_handle_cluster_wait_cmd)

    # Frontend static export + SPA fallback — must stay the LAST
    # registration so its catch-all GET never shadows an API route.
    from openprogram.interfaces.server.frontend import mount_frontend
    mount_frontend(app)

    from openprogram.interfaces.server import route_table
    route_table.install(app)

    return app


# ---------------------------------------------------------------------------
# Server runner (in background thread)
# ---------------------------------------------------------------------------

_server_thread: Optional[threading.Thread] = None
_uvicorn_server = None
_server_stopping = threading.Event()
_server_ready = threading.Event()
_server_ready.set()
_owner_auth_state = None


def wait_for_server_ready(timeout: float = 5.0) -> bool:
    """Wait until the current start_server() lifespan startup hooks have finished."""
    return _server_ready.wait(timeout=timeout)


def start_server(port: int = 18100, open_browser: bool = False) -> threading.Thread:
    """
    Start the visualization server in a background daemon thread.

    Returns the thread object. The server runs until the process exits.
    """
    global _server_thread, _loop, _owner_auth_state

    if _server_thread is not None and _server_thread.is_alive():
        print("Visualizer already running")  # noqa: T201 - terminal status
        return _server_thread

    _server_stopping.clear()
    # The provider runtime is not set up here: whatever needs it sets it up
    # on first use (``initialize_provider_runtime``), and the worker does
    # after the port answers (``runner._after_bind``).
    # Preload the core catalog/streaming entry modules off the event loop before
    # serving so async request handlers do not block on first import (while
    # ``models.providers`` itself keeps PEP 562 lazy exports for CLI/SDK).
    from openprogram.models.providers.catalog import models as _provider_models  # noqa: F401
    from openprogram.models.providers.streaming import stream as _provider_stream  # noqa: F401

    from openprogram.state.paths import get_state_dir
    from openprogram.interfaces.server.owner_auth import OwnerAuthState

    _web_cfg = _web_config()
    _owner_auth_state = OwnerAuthState.start(
        state_dir=get_state_dir(),
        bind_host=_web_cfg["bind_host"],
        port=port,
        allowed_origins=_web_cfg["allowed_origins"],
    )
    # "Open from anywhere" left on: its sidecar comes back with the Worker.
    from openprogram.host.security import remote_access as _remote_access
    try:
        _remote_access.start_anywhere_if_configured(port, _owner_auth_state.allow_origins)
    except Exception:
        logger.warning("could not start the anywhere sidecar", exc_info=True)
    # A revoked phone stops getting notifications with it.
    from openprogram.interfaces.server import web_push as _web_push
    _devices = getattr(_owner_auth_state, "devices", None)
    if _devices is not None:
        _web_push.set_device_check(lambda device_id: any(d.get("id") == device_id for d in _devices.list()))

    # No conversation is read at start-up: each is read when first asked
    # for (``_get_or_create_session``), so opening one never waits behind a
    # walk of every other conversation's log.

    def _run():
        global _loop, _uvicorn_server
        try:
            import uvicorn  # noqa: F401 - missing in an incomplete installation
        except ImportError:
            raise ImportError(
                "uvicorn is required for the web UI. "
                "Reinstall the complete OpenProgram release."
            )

        try:
            app = create_app(owner_auth=_owner_auth_state, port=port)
            _host = _owner_auth_state.bind_host
            from openprogram.interfaces.server.ws_protocol import listener, listener_config
            server = listener(listener_config(app, _host, port))
            _uvicorn_server = server
            if _server_stopping.is_set():
                server.should_exit = True
            from openprogram.interfaces.server.event_loop import new_event_loop
            _loop = new_event_loop()
            # ``changed`` frames go out from this loop, a few at once.
            from openprogram.host._platform import changes as _changes
            loop_for_changes = _loop
            from openprogram.runtime.events import emit_ws_frame as _emit_frame
            _changes.set_publisher(
                lambda delay, callback: loop_for_changes.call_soon_threadsafe(
                    loop_for_changes.call_later, delay, callback),
                _emit_frame)
            # Shown windows of other applications are followed by their
            # events; the thread starts with the first one shown.
            from openprogram.interfaces.server.websocket_actions.embedded_window import start_following
            start_following()
            from openprogram.host._platform.asyncio import install_asyncio_exception_handler

            install_asyncio_exception_handler(_loop)
            asyncio.set_event_loop(_loop)
            _loop.run_until_complete(server.serve())
        finally:
            _server_ready.set()
            from openprogram.host._platform import changes as _changes
            _changes.set_publisher(None)
            if _loop is not None and not _loop.is_closed():
                pending = asyncio.all_tasks(_loop)
                for task in pending:
                    task.cancel()
                if pending:
                    _loop.run_until_complete(asyncio.wait(pending, timeout=0.5))
                _loop.run_until_complete(_loop.shutdown_asyncgens())
                _loop.close()
            _uvicorn_server = None
            from openprogram.host.security.remote_access import anywhere as _anywhere
            _anywhere.stop()
            if _owner_auth_state is not None:
                _owner_auth_state.close()

    _server_ready.clear()
    _server_thread = threading.Thread(target=_run, daemon=True, name="openprogram-visualizer")
    _server_thread.start()

    url = f"http://localhost:{port}"
    from urllib.parse import urlsplit
    from openprogram.host.security.backend_endpoint import is_loopback_host

    binding_scope = (
        "loopback"
        if is_loopback_host(_owner_auth_state.bind_host)
        else "external"
    )
    print(  # noqa: T201 - startup status
        f"OpenProgram API bind={_owner_auth_state.bind_host}:{port} "
        f"binding_scope={binding_scope} "
        f"allowed_origins={sorted(_owner_auth_state.effective_origins)} "
        "forwarded_proto_trust=loopback-peer-only "
        f"token_fingerprint={_owner_auth_state.fingerprint}"
    )
    plaintext_remote_origins = [
        origin
        for origin in sorted(_owner_auth_state.effective_origins)
        if urlsplit(origin).scheme == "http"
        and not is_loopback_host(urlsplit(origin).hostname or "")
    ]
    if plaintext_remote_origins:
        logger.warning("owner token traffic uses unencrypted HTTP for %s",
                       ", ".join(plaintext_remote_origins))

    if open_browser:
        ui_url = (
            url
            if url in _owner_auth_state.effective_origins
            else sorted(_owner_auth_state.effective_origins)[0]
        )

        def _open():
            import time

            from openprogram.host._platform.environment import open_browser_url
            from openprogram.host.security.backend_endpoint import backend_accepts_owner_challenge
            from openprogram.host.security.backend_endpoint import build_owner_auth_url

            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                if backend_accepts_owner_challenge(port):
                    opened = open_browser_url(build_owner_auth_url(
                        ui_url,
                        token=_owner_auth_state.token,
                        effective_origins=_owner_auth_state.effective_origins,
                    ))
                    if not opened:
                        print(  # noqa: T201 - terminal status
                            "Browser not opened: no graphical browser is available"
                        )
                    return
                time.sleep(0.2)
            print("Browser not opened: Web listener ownership was not verified")  # noqa: T201 - terminal status
        threading.Thread(target=_open, daemon=True).start()

    return _server_thread


def stop_server(timeout: float = 2.0) -> bool:
    """Stop admitting work and drain the server before the worker exits."""
    _server_stopping.set()
    server, loop, thread = _uvicorn_server, _loop, _server_thread
    if server is not None and loop is not None and not loop.is_closed():
        loop.call_soon_threadsafe(setattr, server, "should_exit", True)
    if thread is not None and thread is not threading.current_thread():
        thread.join(timeout=max(0.0, timeout))
    return thread is None or not thread.is_alive()
