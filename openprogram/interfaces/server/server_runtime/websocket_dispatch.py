"""Server websocket dispatch."""
from __future__ import annotations

import asyncio
import logging
import queue
import sys
import threading
import time
import uuid
from collections.abc import MutableMapping
from urllib.parse import parse_qs

from starlette.websockets import WebSocketDisconnect

from openprogram.host import runtime_facts
from openprogram.host._platform.disk_space import is_disk_full
from openprogram.host._platform.language import speaking

from .. import client_language, server as state
from ..websocket_actions import interface
from . import first_page, old_conversations
from .slow_replies import note_ws_action

_log = logging.getLogger(__name__)

#: An action that takes this long is logged by name.
SLOW_ACTION_SECONDS = 2.0

#: Read-only actions whose reply the client matches by its own request id.
#: They run beside the connection's ordered lane, so a slow one never delays
#: a later ``chat`` or ``stop``. Every other action keeps the connection's
#: order: it starts only after the frames before it finish. A read still
#: sees every ordered action sent before it (it starts after them), and two
#: frames of the same read action answer in the order sent (a folder's Git
#: reads excepted, see ``_side_lane_key``).
#: ``list_projects`` stays ordered: the web matches ``projects_list`` by
#: type, so a listing begun before a ``create_project`` and answered after
#: it would be taken as the reply to the re-list that follows the create.
#: ``list_context_commits`` stays ordered too: its reply has no request id.
#: ``load_session`` runs here too: the web matches ``session_loaded`` and
#: ``session_history_page`` by request id, a turn's row frames for the
#: conversation are parked until the read's frame is queued
#: (``ReadParking``), and the run frames that follow carry ``run_seq``, so a
#: chat or stop sent after a slow first read of a long conversation starts
#: at once instead of waiting for it.
CONCURRENT_ACTIONS = frozenset({
    "load_session",
    "mark_session_read",
    # A page's first frame. It loads the Programs, and nothing answers it.
    "framework_interface_register",
    "list_branches",
    "session_worktrees",
    "git_folder_status",
    "git_folder_pull_request",
    # Each waits for GitHub.
    "git_pull_requests",
    "git_pull_request",
    "git_pull_request_changes",
    "git_pull_request_prepare",
    "git_pull_request_edit",
    "git_pull_request_state",
    "git_pull_request_review",
    "git_pull_request_ready",
    "git_pull_request_update",
    "git_pull_request_comment",
    "git_pull_request_thread",
    "git_pull_request_merge",
    "git_pull_request_repair",
    "predict_next_prompt",
    # Read again whenever a column of the comparison ends.
    "compare_options",
    "compare_state",
    # Answered by a model while the conversation's own turn runs.
    "side_question",
    "turn_history_state",
    "review_scope",
    "review_file_diff",
    "project_folder_size",
    "project_file_info",
    "project_file_tree",
    "project_file_search",
    "project_text_search",
    # Reading a harness can start its process; nothing waits behind it.
    "list_harnesses",
    # Updating a harness runs its installer for up to minutes.
    "update_harness",
    "check_harness",
    # Cursor replay and session subscriptions never block ordered turns.
    "subscribe_sessions",
    "replay_frames",
    "search_messages",
    "search_session",
    "get_run_dag",
    "get_session_artifacts",
    "get_session_glance",
    "list_security_audit_events",
    "get_security_posture",
    "computer_use_apps",
    "list_ssh_hosts",
    "load_sub_agent_transcript",
    "get_full_tool_output",
})

#: At most this many side reads in flight per connection. A client that
#: sends more waits in the receive loop until one finishes, so a flood of
#: reads is held back by the socket instead of piling up tasks.
MAX_SIDE_TASKS = 32

_PER_SESSION_LANES = frozenset({
    "load_session",
    "mark_session_read",
    "list_branches",
    "session_worktrees",
    "predict_next_prompt",
    "turn_history_state",
    "review_scope",
    "review_file_diff",
    "search_session",
    "get_run_dag",
    "get_session_artifacts",
    "get_session_glance",
    "load_sub_agent_transcript",
    "get_full_tool_output",
    "set_sandbox",
    "set_permission",
})


def _is_concurrent_command(action: object, cmd: dict) -> bool:
    if not isinstance(action, str):
        return False
    if action in CONCURRENT_ACTIONS:
        return True
    # Read-only settings probes (no mutation payload) run beside the ordered lane
    # so clicking into a busy session never stalls unrelated WS frames.
    if action == "set_sandbox" and "sandbox_enabled" not in cmd:
        return True
    if action == "set_permission" and "mode" not in cmd:
        return True
    return False


def _side_lane_key(action: str, cmd: dict) -> object:
    if action in _PER_SESSION_LANES:
        sid = cmd.get("session_id")
        if isinstance(sid, str) and sid:
            return (action, sid)
    if action in ("git_folder_status", "git_folder_pull_request"):
        # A reply matched by its request id needs no order. Waiting here for
        # the read before would keep requests from sharing the next one
        # (``git_reads.shared_git_read``): each would run in turn.
        request_id = cmd.get("request_id")
        if isinstance(request_id, str) and request_id:
            return (action, request_id)
        path = cmd.get("path")
        if isinstance(path, str) and path:
            return (action, path)
    return action


async def _send_operation_error(
    ws,
    cmd: object,
    *,
    code: str,
    retryable: bool = False,
    scope: str | None = None,
    severity: str = "error",
    message: str | None = None,
    exc=None,
) -> None:
    """Persist one safe command failure before enqueueing its wire frame.

    The stored notices are the owner's: a caller signed in as someone else is
    told on the wire and nothing is kept."""
    from openprogram.interfaces.server.ws_errors import (
        in_reader_language,
        operation_error_frame,
        persist_operation_error_frame,
    )
    from openprogram.state.authority import is_scoped_principal

    frame = operation_error_frame(
        cmd,
        code=code,
        retryable=retryable,
        scope=scope,
        severity=severity,
        message=message,
    )
    metadata = frame["data"]
    with speaking(client_language.of_socket(ws)):
        answer = state.json.dumps({**frame, "data": in_reader_language(metadata)})
    import logging
    logger = logging.getLogger("openprogram.interfaces.server")
    if exc is None:
        logger.warning(
            "[ws] command failed correlation_id=%s action=%r session_id=%r "
            "code=%s",
            metadata["correlation_id"],
            metadata["action"],
            metadata["session_id"],
            metadata["code"],
        )
    else:
        logger.error(
            "[ws] action failed correlation_id=%s action=%r session_id=%r "
            "error_type=%s",
            metadata["correlation_id"],
            metadata["action"],
            metadata["session_id"],
            type(exc).__name__,
            exc_info=(type(exc), exc, exc.__traceback__),
        )
    try:
        connection = getattr(ws, "scope", None)
        caller = (connection.get("state") or {}).get("authority") if isinstance(connection, dict) else None
        if not is_scoped_principal(caller):
            persist_operation_error_frame(ws, frame)
    except Exception as store_exc:
        if is_disk_full(store_exc):
            # Closing the connection would take away the one place that can still say it.
            logger.warning("[ws] user error not kept, the disk is full correlation_id=%s", metadata["correlation_id"])
            await ws.send_text(answer)
            return
        logger.critical(
            "[ws] user error persistence failed correlation_id=%s "
            "error_type=%s",
            metadata["correlation_id"],
            type(store_exc).__name__,
            exc_info=(type(store_exc), store_exc, store_exc.__traceback__),
        )
        try:
            await ws.close(code=1011, reason="state_recovery_required")
        except Exception:
            # The socket may already be gone; the disconnect below ends the
            # handler.
            _log.debug(
                "websocket close after persistence failure failed", exc_info=True)
        raise WebSocketDisconnect(1011) from store_exc
    await ws.send_text(answer)


def _socket_closed_by_server(ws) -> bool:
    """Whether this side already closed the socket (so receiving is over)."""
    if getattr(ws, "_closing", False):
        return True
    application_state = getattr(ws, "application_state", None)
    return application_state is not None and getattr(application_state, "name", "") != "CONNECTED"


async def _run_command(ws, cmd: dict) -> None:
    """Run one frame's action and answer its failure on the wire."""
    from openprogram.interfaces.server.rbac import authorize_ws_action
    from openprogram.interfaces.server.remote_machines.forward import refusal
    from openprogram.interfaces.server.ws_errors import OperationError
    from openprogram.state.store.record.old_form import StillOld

    action = str(cmd.get("action") or "")
    allowed, reason = await asyncio.to_thread(
        authorize_ws_action,
        getattr(ws, "scope", None),
        action,
        cmd=cmd,
    )
    if allowed:
        reason = await refusal(ws, cmd)
        allowed = reason is None
    if not allowed:
        denied = {
            "type": "error",
            "error": "forbidden",
            "action": action,
            "detail": reason or "forbidden",
        }
        # Without the id of its transmission a client could not tell whether
        # the answer is to this command or to an earlier one like it.
        named = _refused_command_identity(cmd)
        if named.get("request_id", "").strip():
            denied.update((name, named[name]) for name in ("request_id", "session_id", "client_request_id")
                          if name in named)
        await ws.send_text(state.json.dumps(denied))
        return

    try:
        with speaking(client_language.of_socket(ws)):
            await old_conversations.before_command(cmd)
            await state._handle_ws_command(ws, cmd)
    except WebSocketDisconnect:
        raise
    except StillOld as error:
        await state._send_operation_error(ws, cmd, scope="session", **old_conversations.explanation(error))
    except OperationError as operation_error:
        await state._send_operation_error(
            ws,
            cmd,
            code=operation_error.code,
            retryable=operation_error.retryable,
            scope=operation_error.scope,
            severity=operation_error.severity,
        )
    except Exception as exc:
        await state._send_operation_error(
            ws,
            cmd,
            code="disk_full" if is_disk_full(exc) else "handler_error",
            exc=exc,
        )


async def _run_side_command(ws, cmd: dict, previous) -> None:
    """A read-only frame beside the ordered lane, after the previous frame
    of the same action. A closed socket ends it quietly: the receive loop
    sees the close and tears the connection down."""

    if previous is not None:
        await state.asyncio.wait([previous])
    try:
        await _run_command(ws, cmd)
    except WebSocketDisconnect:
        pass
    except Exception:
        # Answering the failure itself failed; the frame has nowhere to go.
        _log.debug("side websocket action %r failed", cmd.get("action"), exc_info=True)


async def _publish_focus_change(ws, previous: str | None) -> None:
    """Tell the other Workers of a cluster which conversation this connection watches now."""
    focus = getattr(ws, "_focused_session_id", None)
    if focus == previous:
        return
    from .run_slots import _cluster_slot_sync_enabled, publish_ws_observer

    if not _cluster_slot_sync_enabled():
        return
    if focus:
        await state.asyncio.to_thread(publish_ws_observer, focus, True)
    if previous:
        with state._ws_lock:
            still_local = any(
                getattr(c, "_focused_session_id", None) == previous
                for c in state._ws_connections
            )
        if not still_local:
            await state.asyncio.to_thread(publish_ws_observer, previous, False)


def _must_be_held(action: object, held) -> bool:
    """Whether an ordered frame waits beside the connection instead of in its receive loop.

    Until the services a Worker starts after its port are up, an action that
    needs them waits, and the frames after it are the page's own: its
    conversation list and the open conversation. Those go on. The frames that
    wait keep their order, and once the services are up everything new joins
    them until none is left.
    """
    from openprogram.operations.worker import services_ready

    if services_ready.is_ready():
        return held is not None and not held.done()
    return action not in first_page.BEFORE_SERVICES


async def _run_held_command(ws, cmd: dict, previous, ordered) -> None:
    """An ordered frame that needs the services, after the held frames before it.

    ``ordered`` is held while it runs, so it never runs beside a frame of the
    receive loop: a listing begun before a ``create_project`` is answered
    before it.
    """
    from openprogram.operations.worker import services_ready

    if previous is not None:
        await state.asyncio.wait([previous])
    await services_ready.ready(timeout=first_page.SERVICES_WAIT_SECONDS)
    try:
        async with ordered:
            focus = getattr(ws, "_focused_session_id", None)
            await _run_command(ws, cmd)
            await _publish_focus_change(ws, focus)
    except WebSocketDisconnect:
        pass
    except Exception:
        # Answering the failure itself failed; the frame has nowhere to go.
        _log.debug("held websocket action %r failed", cmd.get("action"), exc_info=True)


def _read_voice_cloud_policy() -> str:
    from openprogram.interfaces.speech.speech_to_text import read_cloud_policy
    policy, _approved = read_cloud_policy()
    return policy


async def _greet(ws) -> None:
    """What a new connection is told without asking: the export this Worker
    serves (a page of another one reloads), the provider and, once the first
    page of this start has its conversations, the function list."""
    from openprogram.interfaces.server.frontend import export_id

    try:
        build = await state.asyncio.to_thread(export_id)
        await ws.send_text(state.json.dumps({"type": "frontend_build", "data": {"id": build}}))
        provider = await state.asyncio.to_thread(state._get_provider_info)
        await ws.send_text(state.json.dumps({"type": "provider_info", "data": provider}, default=str))
        wanted = getattr(ws, "_frames", None)
        if wanted is not None and "voice_policy_changed" in wanted:
            policy = await state.asyncio.to_thread(_read_voice_cloud_policy)
            await ws.send_text(state.json.dumps({
                "type": "voice_policy_changed",
                "data": {"cloud_policy": policy},
            }))
        deadline = time.monotonic() + first_page.UNOPENED_SECONDS
        while not first_page.served() and time.monotonic() < deadline:  # noqa: ASYNC110 - a threading.Event set from any thread
            await state.asyncio.sleep(0.1)
        functions = await state.asyncio.to_thread(state._discover_functions)
        await ws.send_text(state.json.dumps({"type": "functions_list", "data": functions}, default=str))
    except WebSocketDisconnect:
        pass
    except Exception:
        # The connection answers what it is asked without them.
        _log.warning("a new connection was not told the provider or the functions", exc_info=True)


async def _websocket_handler(ws):
    """WebSocket endpoint for real-time chat streaming."""

    await ws.accept()

    from openprogram.interfaces.server.ws_delivery import QueuedWebSocket

    ws = QueuedWebSocket(ws, state.asyncio.get_running_loop())
    _note_frames(ws)
    ws.start()

    # Read-only actions in flight beside the ordered lane: the last task per
    # action (the next frame of that action waits for it) and all of them
    # (cancelled when the connection ends).
    side_lanes: dict = {}
    side_tasks: set = set()
    # Ordered frames run one at a time; the latest of those waiting for the
    # Worker's services, and through it the ones before (``_must_be_held``).
    ordered = state.asyncio.Lock()
    held = None
    greeting = None
    try:
        # What a client may rely on this Worker for (a stop that is never
        # refused as stale, a stop that names a send); a client keeps its
        # fallbacks for a Worker that does not say so. ``server`` says who
        # the Worker is and every capability it has (``handshake``). It goes out
        # before the socket is registered, so no broadcast comes first: a client
        # would take that Worker for one that announces nothing and repeat a send
        # under a new id.
        from openprogram.interfaces.server.handshake import server_identity
        from openprogram.runtime.execution.control.submission import CONTROL_CAPABILITIES
        await ws.send_text(state.json.dumps(
            {"type": "worker_capabilities",
             "data": {name: True for name in CONTROL_CAPABILITIES},
             "server": server_identity()}
        ))

        with state._ws_lock:
            state._ws_connections.append(ws)
        # Beside the receive loop: the first function list of a start imports
        # every Program, and the page's own frames do not wait for that.
        greeting = state.asyncio.create_task(_greet(ws))
        # Keep alive — receive pings/messages
        while True:
            try:
                data = await ws.receive_text()
            except RuntimeError as exc:
                # Starlette refuses to receive on a socket this side already
                # closed (a queue overflow, a send failure): that is the end
                # of the connection, not an error of the handler.
                if _socket_closed_by_server(ws):
                    state._log(f"[ws] connection closed by server ({getattr(ws, 'disconnect_reason', None)})")
                    break
                raise exc
            if data == "ping":
                # Not awaited: the queue ahead of it must not hold the next frame.
                ws.enqueue_text_threadsafe(state.json.dumps({"type": "pong"}))
            else:
                try:
                    cmd = state.json.loads(data)
                except state.json.JSONDecodeError:
                    await state._send_operation_error(
                        ws,
                        {},
                        code="invalid_request",
                        scope="system",
                    )
                    continue
                if not isinstance(cmd, dict):
                    await state._send_operation_error(
                        ws,
                        {},
                        code="invalid_request",
                        scope="system",
                    )
                    continue
                action = cmd.get("action")
                _note_shown(ws, cmd)
                client_language.note(ws, cmd)
                prev_focus = getattr(ws, "_focused_session_id", None)
                if _is_concurrent_command(action, cmd):
                    # The connection's protocol and focus are recorded before
                    # any side task runs, as they would be in order.
                    _note_history_protocol(ws, cmd)
                    if action in _SUPERSEDED_SEARCHES:
                        _note_search(ws, cmd)
                    if action == "mark_session_read":
                        ws._focused_session_id = cmd.get("session_id") or None
                        await _publish_focus_change(ws, prev_focus)
                    # Chained behind the previous frame of the same lane
                    # only; the receive loop goes on to the next frame.
                    while len(side_tasks) >= MAX_SIDE_TASKS:
                        await state.asyncio.wait(
                            set(side_tasks), return_when=state.asyncio.FIRST_COMPLETED)
                    lane_key = _side_lane_key(action, cmd)
                    previous = side_lanes.get(lane_key)
                    task = state.asyncio.create_task(
                        _run_side_command(ws, cmd, previous))
                    side_lanes[lane_key] = task
                    side_tasks.add(task)
                    def _finish(finished_task, _key=lane_key):
                        side_tasks.discard(finished_task)
                        if side_lanes.get(_key) is finished_task:
                            side_lanes.pop(_key, None)
                    task.add_done_callback(_finish)
                    continue
                if _must_be_held(action, held):
                    held = state.asyncio.create_task(_run_held_command(ws, cmd, held, ordered))
                    continue
                async with ordered:
                    await _run_command(ws, cmd)
                    await _publish_focus_change(ws, prev_focus)

    except WebSocketDisconnect as e:
        # Normal client departure (refresh/close, codes 1000/1001/1005) —
        # one quiet line, no stack; a traceback here buries real errors.
        state._log(f"[ws] client disconnected ({e.code})")
    except Exception:
        import logging
        # structured + carries the traceback; never dumps a raw trace to stdout
        logging.getLogger("openprogram.interfaces.server").exception("[ws] connection error")
    finally:
        if held is not None and not held.done():
            # A send that arrived before the services were up still runs, as
            # one the receive loop had taken would.
            try:
                await state.asyncio.wait([held])
            except state.asyncio.CancelledError:
                held.cancel()
                raise
        if greeting is not None:
            side_tasks.add(greeting)
        for task in list(side_tasks):
            task.cancel()
        if side_tasks:
            # Cancelled meanwhile, ``gather`` raises a stopped task's CancelledError in
            # place of this handler's own, which the server cannot tell from a crash.
            for task in (await state.asyncio.wait(set(side_tasks)))[0]:
                if not task.cancelled():
                    task.exception()  # read, so that asyncio does not report it as lost
        runtime_facts.load_programs()
        from openprogram.programs._host.framework.interface import release
        release(ws)
        from openprogram.interfaces.server.websocket_actions.webtab import release_connection

        release_connection(ws)
        office_live = sys.modules.get("openprogram.interfaces.server.websocket_actions.files.office_live")
        if office_live is not None:
            office_live.release_connection(ws)
        from openprogram.interfaces.server.server_runtime import private_chats

        private_chats.release(ws)
        from openprogram.state.store.session import waiting_messages

        await state.asyncio.to_thread(waiting_messages.end_edits_of, ws)
        lifecycle = sys.modules.get("openprogram.interfaces.server.websocket_actions.session.lifecycle")
        if lifecycle is not None:  # loaded by the first question asked
            lifecycle.stop_side_questions(ws)
        await interface.application_windows(ws, {})
        from openprogram.interfaces.server.websocket_actions import embedded_window

        await state.asyncio.to_thread(embedded_window.release_ws, ws)
        from openprogram.interfaces.server.transcript import publisher

        publisher.release(ws)
        from openprogram.interfaces.server.remote_machines.forward import release as release_forwarded

        await release_forwarded(ws)
        with state._ws_lock:
            try:
                state._ws_connections.remove(ws)
            except ValueError:
                pass
            focused_session_id = getattr(ws, "_focused_session_id", None)
            has_other_observer = bool(focused_session_id) and any(
                getattr(conn, "_focused_session_id", None) == focused_session_id
                for conn in state._ws_connections
            )
        if focused_session_id and not has_other_observer:
            with state._follow_up_lock:
                follow_up_queue = state._follow_up_queues.get(focused_session_id)
            if follow_up_queue is not None:
                try:
                    follow_up_queue.put_nowait(state._FOLLOW_UP_DISCONNECTED)
                except queue.Full:
                    pass
            else:
                from .run_slots import (
                    _cluster_slot_sync_enabled,
                    claims_elsewhere,
                    has_other_cluster_ws_observer,
                    publish_cluster_follow_up,
                    publish_ws_observer,
                )

                if _cluster_slot_sync_enabled():
                    await state.asyncio.to_thread(publish_ws_observer, focused_session_id, False)
                    has_remote_turn = bool(await state.asyncio.to_thread(claims_elsewhere, focused_session_id))
                    if has_remote_turn:
                        other_cluster = await state.asyncio.to_thread(has_other_cluster_ws_observer, focused_session_id)
                        if not other_cluster:
                            await state.asyncio.to_thread(
                                publish_cluster_follow_up,
                                focused_session_id,
                                {"_disconnected": True, "ts": state.time.time()},
                            )
        await ws.stop()


def _build_ws_action_registry() -> dict:
    """Every action -> handler, all modules imported (``websocket_actions/index.py``).

    The modules internally ``from openprogram.interfaces.server import server
    as _s``, safe because lookup only happens when an action fires at
    WS-message time, well after server.py has finished loading. The Server
    itself uses :class:`ActionTable`, which imports a module on its first action.
    """
    import importlib

    from openprogram.interfaces.server.websocket_actions import index

    table: dict = {}
    for name in index.MODULES:
        table.update(importlib.import_module(f"{_ACTIONS_PACKAGE}.{name}").ACTIONS)
    return table


_ACTIONS_PACKAGE = "openprogram.interfaces.server.websocket_actions"


class ActionTable(MutableMapping):
    """``server.WS_ACTIONS``: the action -> handler table, whose modules load on use.

    An action's module is imported the first time the action arrives, by
    :func:`ready_handler` on a worker thread, so a module's imports never hold
    the event loop; reading a handler directly (``table[action]``) imports it
    where it is read. A handler set here (a test's, a plugin's) wins over the
    module's, as in a plain dict.
    """

    def __init__(self, module_of: dict[str, str] | None = None) -> None:
        if module_of is None:
            from openprogram.interfaces.server.websocket_actions.index import MODULE_OF

            module_of = MODULE_OF
        self._pending = dict(module_of)
        self._handlers: dict = {}
        self._lock = threading.Lock()

    def ready(self, action: str) -> bool:
        """Whether reading ``action`` imports nothing."""
        return action not in self._pending

    def load(self, action: str) -> None:
        """Import the module that answers ``action``, unless done."""
        module = self._pending.get(action)
        if module is None:
            return
        import importlib

        with self._lock:
            if self._pending.get(action) != module:
                return
            actions = importlib.import_module(f"{_ACTIONS_PACKAGE}.{module}").ACTIONS
            for name, owner in list(self._pending.items()):
                if owner == module:
                    self._handlers[name] = actions[name]
                    del self._pending[name]

    def __getitem__(self, action: str):
        self.load(action)
        return self._handlers[action]

    def __setitem__(self, action: str, handler) -> None:
        with self._lock:
            self._pending.pop(action, None)
            self._handlers[action] = handler

    def __delitem__(self, action: str) -> None:
        with self._lock:
            found = self._pending.pop(action, None) is not None
            found = self._handlers.pop(action, None) is not None or found
        if not found:
            raise KeyError(action)

    def __contains__(self, action: object) -> bool:
        return action in self._handlers or action in self._pending

    def __iter__(self):
        return iter([*self._handlers, *(name for name in self._pending if name not in self._handlers)])

    def __len__(self) -> int:
        return len(self._handlers) + sum(1 for name in self._pending if name not in self._handlers)


async def ready_handler(table, action: str):
    """The handler of ``action`` in ``table``, its module imported off the event loop."""
    if isinstance(table, ActionTable) and not table.ready(action):
        await asyncio.to_thread(table.load, action)
    return table.get(action)


def _note_history_protocol(ws, cmd: dict) -> None:
    """The web and the terminal read turns (history protocol 3); every other client gets plain rows."""
    if cmd.get("action") in ("list_sessions", "load_session", "chat") and cmd.get("history_version") == 3:
        ws._history_protocol = 3


def _note_frames(ws) -> None:
    """``?frames=``: the frames this client reads, separated by commas; one that names none gets them all.

    It stands in the address because some frames go out before the client can send any.
    """
    query = (getattr(ws, "scope", None) or {}).get("query_string", b"")
    named = parse_qs(query.decode("latin-1")).get("frames")
    if named:
        ws.take_frames(named[-1].split(","))


def _note_shown(ws, cmd: dict) -> None:
    """``shown``, on any command: the conversations this window shows, which are those it takes text of.

    It is about this connection alone, so it does not travel on with a
    command for another computer; any open forwarded connections receive the
    subset belonging to their machine.
    """
    shown = cmd.pop("shown", None)
    if isinstance(shown, list):
        shown_ids = [session_id for session_id in shown if isinstance(session_id, str)]
        ws.take_text_of(shown_ids)
        if getattr(ws, "_remote_upstreams", None):
            from openprogram.interfaces.server.remote_machines.forward import sync_shown

            sync_shown(ws, shown_ids)


#: Searches that a newer query of the same field ends.
_SUPERSEDED_SEARCHES = frozenset({"search_messages", "project_file_search", "project_text_search"})

#: How many search fields of one connection are remembered for superseding.
_MAX_SEARCH_SCOPES = 8


def _note_search(ws, cmd: dict) -> None:
    """Record a frame of ``_SUPERSEDED_SEARCHES`` when it is received.

    Searches of a connection run one after another. ``search_scope`` names the
    search field a query was typed in; a newer query of the same field makes
    the ones before it unnecessary, waiting or running. A frame without it is always run.
    """
    scope = cmd.get("search_scope")
    if not isinstance(scope, str) or not scope:
        return
    latest = getattr(ws, "_latest_searches", None)
    if latest is None:
        latest = ws._latest_searches = {}
    latest.pop(scope, None)
    latest[scope] = cmd
    if len(latest) > _MAX_SEARCH_SCOPES:
        del latest[next(iter(latest))]


def _valid_uuid_request_id(value: object) -> bool:
    if not isinstance(value, str):
        return False
    try:
        return str(uuid.UUID(value)) == value
    except (ValueError, AttributeError):
        return False


def _validate_file_request(cmd: dict, action: str) -> None:
    """Reject file requests before a handler can start filesystem work."""
    from openprogram.interfaces.server.ws_errors import OperationError

    if action not in state._FILE_REQUEST_ACTIONS:
        return
    if not state._valid_uuid_request_id(cmd.get("request_id")):
        raise OperationError("invalid_request", scope="system")
    if action in state._FILE_MUTATION_ACTIONS:
        key = cmd.get("idempotency_key")
        if not state._valid_uuid_request_id(key):
            raise OperationError("invalid_request", scope="system")


def _refused_command_identity(cmd: dict) -> dict[str, str]:
    """Expose only bounded identifiers to the socket whose command was refused."""
    from openprogram.interfaces.server.ws_errors import safe_operation_metadata

    if not isinstance(cmd, dict):
        return {}
    return {name: value for name in ("action", "session_id", "request_id", "client_request_id", "command_id")
            if (value := safe_operation_metadata(cmd.get(name))) is not None}


async def _handle_ws_command(ws, cmd: dict):
    """Handle a WebSocket command from the client."""
    if state._server_stopping.is_set():
        await ws.send_text(state.json.dumps({"type": "action_error", "data": {
            "code": "worker_stopping", "message": "OpenProgram is restarting. Reconnect before continuing.",
            **_refused_command_identity(cmd),
        }}))
        return
    from openprogram.interfaces.server.ws_errors import safe_operation_metadata

    action = safe_operation_metadata(cmd.get("action"))
    if action is None:
        from openprogram.interfaces.server.ws_errors import OperationError

        raise OperationError("invalid_request", scope="system")
    state._validate_file_request(cmd, action)
    _note_history_protocol(ws, cmd)
    # A client that says who it is (``handshake.client_identity``), kept for
    # the connection's log lines.
    if "client" in cmd and getattr(ws, "_client_identity", None) is None:
        from openprogram.interfaces.server.handshake import client_identity

        identity = client_identity(cmd)
        if identity is not None:
            ws._client_identity = identity
            _log.debug("ws client %s %s", identity.get("name"), identity.get("version"))
    _log.debug("ws command received: action=%s", action)

    # An action on a conversation that lives on another computer goes there.
    from openprogram.interfaces.server.remote_machines.forward import forward
    if await forward(ws, cmd):
        return

    h = await ready_handler(state.WS_ACTIONS, action)
    if h is not None:
        if action not in first_page.BEFORE_SERVICES:
            from openprogram.operations.worker import services_ready
            if not services_ready.is_ready():
                await services_ready.ready(timeout=first_page.SERVICES_WAIT_SECONDS)
        started = time.monotonic()
        try:
            await h(ws, cmd)
        finally:
            # An ordered action holds the connection, so its next frame (a
            # chat send included) waited this long. Naming the slow action
            # traces a send acknowledged late to what held the socket.
            elapsed = time.monotonic() - started
            if action in first_page.ACTIONS:
                first_page.mark()
            concurrent = _is_concurrent_command(action, cmd)
            note_ws_action(action, elapsed, side=concurrent)
            if elapsed >= SLOW_ACTION_SECONDS:
                _log.warning(
                    "ws action %s took %.1fs (session %s); %s",
                    action, elapsed, cmd.get("session_id") or "-",
                    "it ran beside the connection's other frames"
                    if concurrent
                    else "later frames on this connection waited")
        return

    # Unknown action. Silently dropping these is how a frontend command
    # that names a handler nobody wrote (or renamed) looks exactly like a
    # backend that is merely slow — no error, no log, no clue. Say so on
    # both channels. ``apps/web/scripts/ui/check-ws-actions.mjs`` is the guard
    # that keeps this branch unreachable in practice.
    await state._send_operation_error(ws, cmd, code="unknown_action")
