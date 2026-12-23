"""Server broadcasts."""
from __future__ import annotations

import logging
import threading
from typing import Any

from openprogram.host._platform import json_codec
from openprogram.interfaces.server.replay_buffer import (
    BroadcastTopicIndex,
    CrossWorkerBroadcastBridge,
)

from .. import server as state

_log = logging.getLogger(__name__)
_TOPIC_INDEX = BroadcastTopicIndex()
_BRIDGE_LOCK = threading.Lock()
_REMOTE_BRIDGE: CrossWorkerBroadcastBridge | None = None


def get_cross_worker_broadcast_bridge() -> CrossWorkerBroadcastBridge | None:
    """Return the active cross-worker broadcast bridge, if installed."""
    return _REMOTE_BRIDGE


def install_cross_worker_broadcast_bridge(
    adapter: Any = None,
    *,
    worker_id: str | None = None,
    channel: str = "ws_broadcast",
    start_poller: bool = True,
    poll_interval_s: float = 0.25,
) -> CrossWorkerBroadcastBridge:
    """Install (or replace) the process-wide cross-worker WS/SSE broadcast bridge."""
    global _REMOTE_BRIDGE
    uninstall_cross_worker_broadcast_bridge()
    resolved_adapter = adapter
    if resolved_adapter is None:
        from openprogram.state.backend_adapter import get_state_backend_adapter

        resolved_adapter = get_state_backend_adapter()
    bridge = CrossWorkerBroadcastBridge(
        resolved_adapter,
        worker_id=worker_id,
        channel=channel,
        on_remote_frame=_deliver_remote_frame,
    )
    with _BRIDGE_LOCK:
        _REMOTE_BRIDGE = bridge
    if start_poller:
        bridge.start(poll_interval_s=poll_interval_s)
    return bridge


def uninstall_cross_worker_broadcast_bridge() -> None:
    """Stop and clear the process-wide cross-worker broadcast bridge."""
    global _REMOTE_BRIDGE
    with _BRIDGE_LOCK:
        bridge = _REMOTE_BRIDGE
        _REMOTE_BRIDGE = None
    if bridge is not None:
        bridge.stop(timeout_s=1.0)


def get_broadcast_topic_index() -> BroadcastTopicIndex:
    """Return process-wide WebSocket broadcast topic index."""
    return _TOPIC_INDEX


def reset_broadcast_topic_index() -> None:
    """Reset process-wide WebSocket broadcast topic index (test isolation)."""
    _TOPIC_INDEX.clear()


def _resolve_frame_workspace(envelope: Any, session_id: str | None) -> str | None:
    if isinstance(envelope, dict):
        ws = envelope.get("workspace_id")
        if isinstance(ws, str) and ws:
            return ws
        data = envelope.get("data")
        if isinstance(data, dict):
            ws = data.get("workspace_id")
            if isinstance(ws, str) and ws:
                return ws
    if isinstance(session_id, str) and session_id:
        try:
            from openprogram.runtime.execution.projections.public import project_id_for_session

            resolved = project_id_for_session(session_id)
            if isinstance(resolved, str) and resolved:
                return resolved
        except Exception:
            _log.debug("workspace resolution failed for session %s", session_id, exc_info=True)
    return None


def _prepare_and_record(
    msg: str | dict[str, Any],
    *,
    principal_id: str | None = None,
) -> tuple[Any, str | None, str | None]:
    from openprogram.interfaces.server.replay_buffer import (
        extract_session_id,
        get_replay_buffer,
    )
    from openprogram.interfaces.server.ws_delivery import (
        PreparedFrame,
        prepare_frame,
        prepare_preencoded_frame,
    )

    buf = get_replay_buffer()
    bridge = _REMOTE_BRIDGE
    on_event_loop = False
    if bridge is not None:
        try:
            import asyncio as _asyncio

            _asyncio.get_running_loop()
            on_event_loop = True
        except RuntimeError:
            on_event_loop = False
    if isinstance(msg, dict):
        session_id = extract_session_id(msg)
        workspace_id = _resolve_frame_workspace(msg, session_id)
        cluster_seq: int | None = None
        if bridge is not None and not on_event_loop:
            try:
                raw_unstamped = json_codec.dumps_text(msg)
                cluster_seq = bridge.publish_local(
                    raw_unstamped,
                    session_id=session_id,
                    principal_id=principal_id,
                    workspace_id=workspace_id,
                )
            except Exception:
                cluster_seq = None
        _seq, stamped_payload, stamped_env = buf.record_envelope(
            msg,
            session_id=session_id,
            principal_id=principal_id,
            workspace_id=workspace_id,
            seq=cluster_seq,
        )
        prepared = prepare_preencoded_frame(stamped_payload, envelope=stamped_env)
        if cluster_seq is None:
            _publish_to_bridge(
                stamped_payload,
                session_id=session_id,
                principal_id=principal_id,
                workspace_id=workspace_id,
            )
        return prepared, session_id, workspace_id

    prepared = prepare_frame(msg)
    session_id = extract_session_id(prepared.envelope)
    workspace_id = _resolve_frame_workspace(prepared.envelope, session_id)
    if isinstance(prepared.envelope, dict) and "seq" not in prepared.envelope:
        cluster_seq = None
        if bridge is not None and not on_event_loop:
            try:
                cluster_seq = bridge.publish_local(
                    prepared.payload if isinstance(prepared, PreparedFrame) else msg,
                    session_id=session_id,
                    principal_id=principal_id,
                    workspace_id=workspace_id,
                )
            except Exception:
                cluster_seq = None
        _seq, stamped_payload, stamped_env = buf.record_envelope(
            prepared.envelope,
            session_id=session_id,
            principal_id=principal_id,
            workspace_id=workspace_id,
            seq=cluster_seq,
        )
        prepared = prepare_preencoded_frame(stamped_payload, envelope=stamped_env)
        bridge_payload = stamped_payload
    else:
        cluster_seq = None
        bridge_payload = prepared.payload if isinstance(prepared, PreparedFrame) else msg
        if bridge is not None and not on_event_loop:
            try:
                cluster_seq = bridge.publish_local(
                    bridge_payload,
                    session_id=session_id,
                    principal_id=principal_id,
                    workspace_id=workspace_id,
                )
            except Exception:
                cluster_seq = None
        buf.record(
            bridge_payload,
            session_id=session_id,
            principal_id=principal_id,
            workspace_id=workspace_id,
            seq=cluster_seq,
        )
    if cluster_seq is None:
        _publish_to_bridge(
            bridge_payload,
            session_id=session_id,
            principal_id=principal_id,
            workspace_id=workspace_id,
        )
    return prepared, session_id, workspace_id


def _publish_to_bridge(
    payload: str,
    *,
    session_id: str | None,
    principal_id: str | None,
    workspace_id: str | None,
) -> None:
    bridge = _REMOTE_BRIDGE
    if bridge is None:
        return
    try:
        if getattr(bridge, "is_async_publish_active", False):
            bridge.enqueue_local(
                payload,
                session_id=session_id,
                principal_id=principal_id,
                workspace_id=workspace_id,
            )
        else:
            bridge.publish_local(
                payload,
                session_id=session_id,
                principal_id=principal_id,
                workspace_id=workspace_id,
            )
    except Exception:
        _log.debug("cross-worker broadcast publish failed", exc_info=True)


def _ws_allows_broadcast(
    ws: Any,
    envelope: Any,
    session_id: str | None,
    workspace_id: str | None = None,
) -> bool:
    scope = getattr(ws, "scope", None)
    if not isinstance(scope, dict):
        return True
    req_state = scope.get("state")
    if not isinstance(req_state, dict):
        return True
    from openprogram.state.authority import SCOPED_SPEAKER_KINDS

    authority = req_state.get("authority")
    if not isinstance(authority, dict) or authority.get("speaker_kind") not in SCOPED_SPEAKER_KINDS:
        return True
    ws_tenant = authority.get("workspace_id")
    if isinstance(ws_tenant, str) and ws_tenant:
        frame_ws = workspace_id if workspace_id is not None else _resolve_frame_workspace(envelope, session_id)
        if frame_ws != ws_tenant:
            return False
    bound_session = req_state.get("session_id")
    if isinstance(bound_session, str) and bound_session and (session_id is None or session_id != bound_session):
        return False
    return True


def _deliver_prepared_to_local_ws(
    prepared: Any,
    *,
    session_id: str | None,
    workspace_id: str | None = None,
    principal_id: str | None = None,
    exclude: Any = None,
) -> None:
    from openprogram.interfaces.server.ws_delivery import send_to_connection
    from openprogram.interfaces.server.ws_errors import principal_id_for_websocket

    with state._ws_lock:
        if not state._ws_connections:
            return
        conns = _TOPIC_INDEX.candidates(list(state._ws_connections), session_id)
    envelope = getattr(prepared, "envelope", None)
    for ws in conns:
        if ws is exclude:
            continue
        if not _ws_allows_broadcast(ws, envelope, session_id, workspace_id):
            continue
        accepts = getattr(ws, "accepts_session", None)
        if callable(accepts) and not accepts(session_id):
            continue
        if principal_id is not None:
            try:
                matches = principal_id_for_websocket(ws) == principal_id
            except PermissionError:
                matches = False
            if not matches:
                continue
        send_to_connection(ws, prepared, state._loop)


def _deliver_remote_frame(
    payload: str,
    session_id: str | None,
    principal_id: str | None,
    workspace_id: str | None,
) -> None:
    from openprogram.interfaces.server.ws_delivery import prepare_frame

    prepared = prepare_frame(payload)
    _deliver_prepared_to_local_ws(
        prepared,
        session_id=session_id,
        workspace_id=workspace_id,
        principal_id=principal_id,
    )


def _broadcast(msg: str | dict[str, Any], *, exclude=None):
    """Send a message to all connected WebSocket clients but ``exclude``."""
    prepared, session_id, workspace_id = _prepare_and_record(msg)
    _deliver_prepared_to_local_ws(
        prepared,
        session_id=session_id,
        workspace_id=workspace_id,
        exclude=exclude,
    )


def _broadcast_to_principal(
    msg: str | dict[str, Any],
    principal_id: str,
    *,
    exclude=None,
) -> None:
    """Send one owner-scoped state transition to matching connections."""
    prepared, session_id, workspace_id = _prepare_and_record(msg, principal_id=principal_id)
    _deliver_prepared_to_local_ws(
        prepared,
        session_id=session_id,
        workspace_id=workspace_id,
        principal_id=principal_id,
        exclude=exclude,
    )


def _log(text: str):
    """Webui server log line.

    Stdout print is gated on "are we actually running as the webui
    server right now?" — when ``start_server`` has booted, the
    ``_server_thread`` global is alive, and stdout is the server's
    terminal where logs belong. Without that guard, every CLI REPL
    call that just imports ``runtime_management`` (which calls this
    via ``_log``) would pollute the chat transcript with "[probe] xxx
    unavailable", "[restore] ...", etc.

    ``OPENPROGRAM_DEBUG_RUNTIME=1`` mirrors lines to stderr regardless
    of mode for devs tracing CLI startup.
    """
    if state._server_thread is not None and state._server_thread.is_alive():
        print(text)  # noqa: T201 - server terminal log
    else:
        import os as _os
        if _os.environ.get("OPENPROGRAM_DEBUG_RUNTIME", "").strip() in ("1", "true", "yes"):
            import sys as _sys
            print(text, file=_sys.stderr, flush=True)  # noqa: T201 - debug mirror
