"""A2A JSON-RPC executor, SSE event bus, DLP filtering & SSRF-safe push delivery."""
from __future__ import annotations

import asyncio
import contextlib
from dataclasses import replace
import inspect
import json
import logging
import secrets
import threading
from typing import Any, Awaitable, Callable

from openprogram.interfaces.a2a.protocol import (
    build_agent_card,
    extract_text_from_message,
    make_artifact_update_event,
    make_status_update_event,
    validate_a2a_message,
)
from openprogram.state.protocols.a2a import A2ATaskRecord, A2A_TERMINAL_STATES, get_a2a_store

_log = logging.getLogger(__name__)
A2ATaskHandler = Callable[[A2ATaskRecord, dict[str, Any]], Awaitable[dict[str, Any] | str] | dict[str, Any] | str]
_MAX_SUBSCRIBERS_PER_TASK = 32
_A2A_CANCEL_KV_NS = "a2a_cancel"


def _default_task_handler(rec: A2ATaskRecord, message: dict[str, Any]) -> dict[str, Any]:
    prompt_text = extract_text_from_message(message).strip()
    reply_text = f"Processed task {rec.task_id}: {prompt_text}" if prompt_text else f"Processed task {rec.task_id}"
    return {
        "name": "agent-response",
        "parts": [{"kind": "text", "text": reply_text}],
        "message": {
            "kind": "message",
            "messageId": f"msg_{secrets.token_urlsafe(8)}",
            "role": "agent",
            "parts": [{"kind": "text", "text": reply_text}],
        },
    }


def _validate_webhook_url(raw_url: str) -> str:
    from openprogram.host.security.safe_http import proxy_resolves
    from openprogram.host.security.url_policy import URLPolicyError, URLTrustClass, evaluate_url

    url = str(raw_url or "").strip()
    if not url:
        raise ValueError("push notification url must not be empty")
    try:
        dec = evaluate_url(
            "a2a_push_webhook",
            "POST",
            url,
            trust_class=URLTrustClass.UNTRUSTED_PUBLIC,
            allowed_methods=frozenset({"POST"}),
            # Delivery goes through the managed client: decide as it will.
            proxy_resolves=proxy_resolves("a2a.push_notification", url),
        )
    except URLPolicyError as exc:
        raise PermissionError(f"SSRF blocked push webhook URL: {exc}") from exc
    return dec.normalized_url


def _inspect_dlp_artifact(
    parts: list[dict[str, Any]],
    *,
    workspace_id: str,
    org_id: str | None,
) -> tuple[list[dict[str, Any]], bool]:
    """Run tenant DLP inspection across outbound A2A artifact text parts."""
    try:
        from openprogram.state.safeguards.dlp import get_dlp_engine

        engine = get_dlp_engine()
    except Exception:
        return parts, False

    out_parts: list[dict[str, Any]] = []
    for part in parts:
        if isinstance(part, dict) and part.get("kind") == "text" and isinstance(part.get("text"), str):
            res = engine.inspect_text(part["text"], workspace_id=workspace_id, org_id=org_id)
            if res.blocked:
                return [], True
            out_parts.append({"kind": "text", "text": res.sanitized_text})
        else:
            out_parts.append(part)
    return out_parts, False


class A2AService:
    """Coordinates A2A task execution, SSE subscriber fanout & webhook notifications."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any] | None]]] = {}
        self._running: dict[str, asyncio.Task[Any]] = {}
        self._mirror_tasks: set[asyncio.Task[Any]] = set()
        self._handler: A2ATaskHandler | None = None

    def set_handler(self, handler: A2ATaskHandler | None) -> None:
        with self._lock:
            self._handler = handler

    def _get_handler(self) -> A2ATaskHandler:
        with self._lock:
            return self._handler or _default_task_handler

    def subscribe(self, task_id: str) -> asyncio.Queue[dict[str, Any] | None]:
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=256)
        with self._lock:
            subs = self._subscribers.setdefault(task_id, set())
            if len(subs) >= _MAX_SUBSCRIBERS_PER_TASK:
                oldest = next(iter(subs))
                subs.discard(oldest)
                try:
                    oldest.put_nowait(None)
                except asyncio.QueueFull:
                    pass
            subs.add(q)
        return q

    def unsubscribe(self, task_id: str, q: asyncio.Queue[dict[str, Any] | None]) -> None:
        with self._lock:
            subs = self._subscribers.get(task_id)
            if subs is not None:
                subs.discard(q)
                if not subs:
                    self._subscribers.pop(task_id, None)

    def publish_status(
        self,
        task_id: str,
        context_id: str,
        text: str,
        *,
        state: str = "working",
        final: bool = False,
    ) -> None:
        """Emit an intermediate or status event for ``task_id`` locally and over cluster LiveEventBus."""
        status_msg = {
            "kind": "message",
            "role": "agent",
            "parts": [{"kind": "text", "text": str(text or "")}],
        }
        ev = make_status_update_event(task_id, context_id, state, message=status_msg, final=final)
        self._publish(task_id, ev)

    def _mirror_event_to_cluster(self, task_id: str, event: dict[str, Any] | None) -> None:
        with contextlib.suppress(Exception):
            from openprogram.state.backend_adapter import distributed_coordination_enabled
            from openprogram.state.live_events import get_live_event_bus

            if not distributed_coordination_enabled():
                return
            bus = get_live_event_bus()
            ev_kind = "a2a.terminal" if event is None else "a2a.event"
            payload = {"event": event, "terminal": event is None}
            topic = f"a2a:{task_id}"
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                bus.publish(topic, ev_kind, payload)
                return
            task = asyncio.create_task(
                asyncio.to_thread(bus.publish, topic, ev_kind, payload),
                name=f"a2a-mirror:{task_id[:12]}",
            )
            self._mirror_tasks.add(task)
            task.add_done_callback(self._mirror_tasks.discard)

    def _publish(self, task_id: str, event: dict[str, Any] | None) -> None:
        with self._lock:
            subs = list(self._subscribers.get(task_id, ()))
        for q in subs:
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                _log.debug("A2A subscriber queue full for task %s", task_id)
        self._mirror_event_to_cluster(task_id, event)

    async def _deliver_push_notifications(
        self,
        rec: A2ATaskRecord,
        payload: dict[str, Any],
    ) -> None:
        from openprogram.host.security.safe_http import safe_async_client
        from openprogram.interfaces.a2a.client import A2AClientError, evaluate_a2a_url

        configs, err = await asyncio.to_thread(
            get_a2a_store().list_push_configs,
            rec.task_id,
            workspace_id=rec.workspace_id,
            org_id=rec.org_id,
            is_owner=True,
        )
        if err or not configs:
            return
        body = json.dumps(payload, ensure_ascii=False, default=str)
        if len(body.encode("utf-8")) > 262_144:
            return
        for cfg in configs:
            try:
                decision = await evaluate_a2a_url(
                    cfg.url,
                    consumer="a2a_push_webhook",
                    method="POST",
                    allow_private=False,
                )
            except A2AClientError as exc:
                _log.warning("A2A push delivery blocked for %s (%s): %s", rec.task_id, cfg.url, exc)
                continue
            hdrs = {"Content-Type": "application/json"}
            if cfg.token:
                hdrs["X-A2A-Notification-Token"] = cfg.token
                if any(s.strip().lower() == "bearer" for s in cfg.auth_schemes):
                    hdrs["Authorization"] = f"Bearer {cfg.token}"
            try:
                # The client chose this URL: public addresses only, no redirects.
                async with safe_async_client("a2a.push_notification", timeout=3.0) as client:
                    await client.post(decision.normalized_url, content=body.encode("utf-8"), headers=hdrs)
            except Exception:
                _log.debug("A2A push delivery failed for %s -> %s", rec.task_id, cfg.url, exc_info=True)

    async def execute_task(
        self, rec: A2ATaskRecord, message: dict[str, Any], *, caller: dict[str, Any],
    ) -> A2ATaskRecord:
        store = get_a2a_store()
        working_msg = {"kind": "message", "role": "agent", "parts": [{"kind": "text", "text": "Working"}]}
        rec = await asyncio.to_thread(store.transition_task, rec.task_id, state="working", status_message=working_msg) or rec
        self._publish(rec.task_id, make_status_update_event(rec.task_id, rec.context_id, "working", message=working_msg, final=False))

        exec_task_ref = asyncio.current_task()
        cancel_watch_task: asyncio.Task[None] | None = None
        resumed_remotely = False

        async def _watch_remote_cancel() -> None:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if not distributed_coordination_enabled():
                return
            adapter = get_state_backend_adapter()
            while True:
                await asyncio.sleep(0.25)
                raw = await asyncio.to_thread(adapter.get, _A2A_CANCEL_KV_NS, rec.task_id)
                if raw is not None and exec_task_ref is not None and not exec_task_ref.done():
                    exec_task_ref.cancel()
                    return

        with contextlib.suppress(Exception):
            from openprogram.state.backend_adapter import distributed_coordination_enabled

            if distributed_coordination_enabled():
                cancel_watch_task = asyncio.create_task(_watch_remote_cancel(), name=f"a2a-cancel-watch:{rec.task_id}")

        try:
            from openprogram.state.trace_context import (
                bind_trace_context,
                new_child_span,
                parse_traceparent,
            )

            handler = self._get_handler()
            with contextlib.ExitStack() as tp_stack:
                parsed_tp = parse_traceparent((rec.metadata or {}).get("traceparent"))
                if parsed_tp is not None:
                    tp_stack.enter_context(
                        bind_trace_context(trace_id=parsed_tp[0], span_id=parsed_tp[1])
                    )
                    tp_stack.enter_context(new_child_span())
                out = handler(replace(rec, caller=caller), message)
                if inspect.isawaitable(out):
                    out = await out

            if isinstance(out, str):
                raw_parts: list[dict[str, Any]] = [{"kind": "text", "text": out}]
                art_name = "agent-response"
                reply_msg: dict[str, Any] | None = {
                    "kind": "message",
                    "messageId": f"msg_{secrets.token_urlsafe(8)}",
                    "role": "agent",
                    "parts": [{"kind": "text", "text": out}],
                }
            elif isinstance(out, dict) and out.get("kind") == "resumed-remotely":
                resumed_remotely = True
                latest, _ = await asyncio.to_thread(
                    store.get_task,
                    rec.task_id,
                    workspace_id=rec.workspace_id,
                    org_id=rec.org_id,
                    is_owner=True,
                )
                self._publish(rec.task_id, None)
                return latest or rec
            elif isinstance(out, dict) and out.get("kind") == "input-required":
                prompt_msg = out.get("message") if isinstance(out.get("message"), dict) else {
                    "kind": "message",
                    "messageId": f"msg_{secrets.token_urlsafe(8)}",
                    "role": "agent",
                    "parts": [{"kind": "text", "text": str(out.get("text") or "Additional input required")}],
                }
                if isinstance(prompt_msg.get("parts"), list):
                    safe_p_parts, p_blocked = await asyncio.to_thread(
                        _inspect_dlp_artifact,
                        prompt_msg["parts"],
                        workspace_id=rec.workspace_id,
                        org_id=rec.org_id,
                    )
                    if p_blocked:
                        safe_p_parts = [{"kind": "text", "text": "dlp_blocked"}]
                    prompt_msg = {**prompt_msg, "parts": safe_p_parts}
                pending_wait = out.get("pending_wait") if isinstance(out.get("pending_wait"), dict) else None
                if pending_wait is None:
                    pmeta = prompt_msg.get("metadata") if isinstance(prompt_msg.get("metadata"), dict) else {}
                    wid = str(out.get("wait_id") or pmeta.get("wait_id") or "").strip()
                    sid = str(pmeta.get("session_id") or "").strip()
                    ex_id = str(pmeta.get("execution_id") or "").strip()
                    if wid or sid or ex_id:
                        pending_wait = {"wait_id": wid, "session_id": sid, "execution_id": ex_id}
                rec = await asyncio.to_thread(
                    store.transition_task,
                    rec.task_id,
                    state="input-required",
                    status_message=prompt_msg,
                    append_history=prompt_msg,
                    metadata_patch={"pending_wait": pending_wait} if pending_wait is not None else None,
                ) or rec
                ev = make_status_update_event(
                    rec.task_id,
                    rec.context_id,
                    "input-required",
                    message=prompt_msg,
                    final=True,
                )
                self._publish(rec.task_id, ev)
                await self._deliver_push_notifications(rec, rec.to_a2a_task_dict())
                self._publish(rec.task_id, None)
                return rec
            elif isinstance(out, dict):
                raw_parts = list(out.get("parts") or [{"kind": "text", "text": str(out.get("text") or "")}])
                art_name = str(out.get("name") or "agent-response")
                reply_msg = out.get("message") if isinstance(out.get("message"), dict) else None
            else:
                raw_parts = [{"kind": "text", "text": str(out)}]
                art_name = "agent-response"
                reply_msg = None

            safe_parts, blocked = await asyncio.to_thread(
                _inspect_dlp_artifact,
                raw_parts,
                workspace_id=rec.workspace_id,
                org_id=rec.org_id,
            )
            if blocked:
                fail_msg = {"kind": "message", "role": "agent", "parts": [{"kind": "text", "text": "dlp_blocked"}]}
                rec = await asyncio.to_thread(
                    store.transition_task,
                    rec.task_id,
                    state="failed",
                    status_message=fail_msg,
                    append_history=fail_msg,
                    metadata_patch={"pending_wait": None},
                ) or rec
                ev = make_status_update_event(rec.task_id, rec.context_id, "failed", message=fail_msg, final=True)
                self._publish(rec.task_id, ev)
                await self._deliver_push_notifications(rec, rec.to_a2a_task_dict())
                self._publish(rec.task_id, None)
                return rec

            if reply_msg is not None and isinstance(reply_msg.get("parts"), list):
                safe_msg_parts, msg_blocked = await asyncio.to_thread(
                    _inspect_dlp_artifact,
                    reply_msg["parts"],
                    workspace_id=rec.workspace_id,
                    org_id=rec.org_id,
                )
                if msg_blocked:
                    safe_msg_parts = [{"kind": "text", "text": "dlp_blocked"}]
                reply_msg = {**reply_msg, "parts": safe_msg_parts}

            artifact = {
                "artifactId": f"art_{secrets.token_urlsafe(8)}",
                "name": art_name,
                "parts": safe_parts,
            }
            done_msg = reply_msg or {"kind": "message", "role": "agent", "parts": safe_parts}
            rec = await asyncio.to_thread(
                store.transition_task,
                rec.task_id,
                state="completed",
                status_message=done_msg,
                append_history=done_msg,
                append_artifact=artifact,
                metadata_patch={"pending_wait": None},
            ) or rec
            self._publish(rec.task_id, make_artifact_update_event(rec.task_id, rec.context_id, artifact, last_chunk=True))
            ev = make_status_update_event(rec.task_id, rec.context_id, "completed", message=done_msg, final=True)
            self._publish(rec.task_id, ev)
            await self._deliver_push_notifications(rec, rec.to_a2a_task_dict())
            self._publish(rec.task_id, None)
            return rec
        except asyncio.CancelledError:
            cancel_msg = {"kind": "message", "role": "agent", "parts": [{"kind": "text", "text": "Task canceled"}]}
            rec = await asyncio.to_thread(
                store.transition_task,
                rec.task_id,
                state="canceled",
                status_message=cancel_msg,
                metadata_patch={"pending_wait": None},
            ) or rec
            self._publish(rec.task_id, make_status_update_event(rec.task_id, rec.context_id, "canceled", message=cancel_msg, final=True))
            self._publish(rec.task_id, None)
            raise
        except Exception as exc:
            _log.debug("A2A task %s execution failed: %s", rec.task_id, exc, exc_info=True)
            err_msg = {"kind": "message", "role": "agent", "parts": [{"kind": "text", "text": "Agent task execution failed"}]}
            rec = await asyncio.to_thread(
                store.transition_task,
                rec.task_id,
                state="failed",
                status_message=err_msg,
                metadata_patch={"pending_wait": None},
            ) or rec
            self._publish(rec.task_id, make_status_update_event(rec.task_id, rec.context_id, "failed", message=err_msg, final=True))
            await self._deliver_push_notifications(rec, rec.to_a2a_task_dict())
            self._publish(rec.task_id, None)
            return rec
        finally:
            if cancel_watch_task is not None and not cancel_watch_task.done():
                cancel_watch_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await cancel_watch_task
            if not resumed_remotely:
                with contextlib.suppress(Exception):
                    from openprogram.state.backend_adapter import (
                        distributed_coordination_enabled,
                        get_state_backend_adapter,
                    )

                    if distributed_coordination_enabled():
                        await asyncio.to_thread(
                            get_state_backend_adapter().delete,
                            _A2A_CANCEL_KV_NS,
                            rec.task_id,
                        )

    def start_background_task(
        self, rec: A2ATaskRecord, message: dict[str, Any], *, caller: dict[str, Any],
    ) -> asyncio.Task[A2ATaskRecord]:
        task = asyncio.create_task(self.execute_task(rec, message, caller=caller), name=f"a2a-task:{rec.task_id}")
        with self._lock:
            self._running[rec.task_id] = task

        def _done(_t: asyncio.Task[Any]) -> None:
            with self._lock:
                self._running.pop(rec.task_id, None)

        task.add_done_callback(_done)
        return task

    def _signal_cluster_cancel(self, task_id: str) -> None:
        with contextlib.suppress(Exception):
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if distributed_coordination_enabled():
                get_state_backend_adapter().set(_A2A_CANCEL_KV_NS, task_id, b"1", ttl_s=300.0)

    def cancel_running_task(self, task_id: str, *, task_rec: Any = None) -> bool:
        self._signal_cluster_cancel(task_id)
        paused_cancelled = False
        with contextlib.suppress(Exception):
            from openprogram.interfaces.a2a.runtime_adapter import cancel_a2a_paused_turn

            paused_cancelled = bool(cancel_a2a_paused_turn(task_id, task_rec=task_rec))
        with self._lock:
            task = self._running.pop(task_id, None)
        if task is not None and not task.done():
            task.cancel()
            return True
        return paused_cancelled

    def cancel_and_notify(self, task_id: str, *, context_id: str = "") -> bool:
        cancelled = self.cancel_running_task(task_id)
        self._publish(task_id, make_status_update_event(task_id, context_id, "canceled", final=True))
        self._publish(task_id, None)
        return cancelled

    async def handle_rpc(
        self,
        payload: dict[str, Any],
        *,
        workspace_id: str,
        org_id: str | None,
        principal_id: str,
        caller: dict[str, Any],
        is_owner: bool,
        base_url: str,
        has_invoke_scope: bool,
        has_read_scope: bool,
    ) -> tuple[dict[str, Any] | None, Any | None]:
        """Handle one A2A JSON-RPC request. Returns ``(json_response, sse_generator_or_none)``."""
        req_id = payload.get("id")
        method = str(payload.get("method") or "").strip()
        params = payload.get("params") if isinstance(payload.get("params"), dict) else {}

        def _err(code: int, message: str) -> tuple[dict[str, Any], None]:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}, None

        if payload.get("jsonrpc") != "2.0" or not method:
            return _err(-32600, "Invalid JSON-RPC request")

        store = get_a2a_store()

        if method in {"message/send", "tasks/send", "message/stream", "tasks/sendSubscribe"}:
            if not is_owner and not has_invoke_scope:
                return _err(-32003, "Forbidden: a2a:invoke scope required")
            try:
                msg = validate_a2a_message(params.get("message"))
            except ValueError as exc:
                return _err(-32602, str(exc))
            from openprogram.state.trace_context import current_traceparent

            ctx_id = msg.get("contextId") or (str(params["contextId"]) if params.get("contextId") else None)
            req_tid = msg.get("taskId") or (str(params["id"]) if params.get("id") else None)
            meta = dict(params.get("metadata")) if isinstance(params.get("metadata"), dict) else {}
            # The Worker records which question a task waits on.
            meta.pop("pending_wait", None)
            active_tp = current_traceparent()
            if active_tp and "traceparent" not in meta:
                meta["traceparent"] = active_tp

            if req_tid:
                existing, g_err = await asyncio.to_thread(
                    store.get_task,
                    req_tid,
                    workspace_id=workspace_id,
                    org_id=org_id,
                    is_owner=is_owner,
                )
                if g_err == 403:
                    return _err(-32003, "Forbidden: cross-tenant task access denied")
                if existing is not None:
                    if existing.state in A2A_TERMINAL_STATES:
                        return _err(-32002, f"Task {req_tid} is already {existing.state}")
                    with self._lock:
                        already_running = req_tid in self._running
                    if existing.state == "working" or already_running:
                        return _err(-32002, f"Task {req_tid} is already running")
                    rec = await asyncio.to_thread(
                        store.transition_task,
                        existing.task_id,
                        state="submitted",
                        append_history=msg,
                        metadata_patch={"traceparent": active_tp} if active_tp else None,
                    ) or existing
                else:
                    try:
                        rec = await asyncio.to_thread(
                            store.create_task,
                            workspace_id=workspace_id,
                            org_id=org_id,
                            owner_principal_id=principal_id,
                            context_id=ctx_id,
                            task_id=req_tid,
                            initial_message=msg,
                            metadata=meta,
                        )
                    except ValueError as exc:
                        return _err(-32602, str(exc))
            else:
                rec = await asyncio.to_thread(
                    store.create_task,
                    workspace_id=workspace_id,
                    org_id=org_id,
                    owner_principal_id=principal_id,
                    context_id=ctx_id,
                    initial_message=msg,
                    metadata=meta,
                )

            if method in {"message/stream", "tasks/sendSubscribe"}:
                q = self.subscribe(rec.task_id)
                self.start_background_task(rec, msg, caller=caller)

                async def _stream_events():
                    try:
                        yield f"data: {json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': rec.to_a2a_task_dict()})}\n\n"
                        while True:
                            try:
                                ev = await asyncio.wait_for(q.get(), timeout=15.0)
                            except TimeoutError:
                                yield ": keepalive\n\n"
                                continue
                            if ev is None:
                                break
                            yield f"data: {json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': ev})}\n\n"
                    finally:
                        self.unsubscribe(rec.task_id, q)

                return None, _stream_events()

            final_rec = await self.execute_task(rec, msg, caller=caller)
            return {"jsonrpc": "2.0", "id": req_id, "result": final_rec.to_a2a_task_dict()}, None

        if method == "tasks/get":
            if not is_owner and not (has_read_scope or has_invoke_scope):
                return _err(-32003, "Forbidden: a2a:read scope required")
            tid = str(params.get("id") or params.get("taskId") or "").strip()
            rec, g_err = await asyncio.to_thread(
                store.get_task,
                tid,
                workspace_id=workspace_id,
                org_id=org_id,
                is_owner=is_owner,
            )
            if g_err == 403:
                return _err(-32003, "Forbidden: cross-tenant task access denied")
            if rec is None:
                return _err(-32001, "Task not found")
            hl = params.get("historyLength")
            if hl is not None and (isinstance(hl, bool) or not isinstance(hl, int)):
                return _err(-32602, "historyLength must be an integer")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": rec.to_a2a_task_dict(history_length=hl),
            }, None

        if method == "tasks/list":
            if not is_owner and not (has_read_scope or has_invoke_scope):
                return _err(-32003, "Forbidden: a2a:read scope required")
            raw_limit = params.get("limit", 50)
            if raw_limit is not None and (isinstance(raw_limit, bool) or not isinstance(raw_limit, int)):
                return _err(-32602, "limit must be an integer")
            recs = await asyncio.to_thread(
                store.list_tasks,
                workspace_id=workspace_id,
                org_id=org_id,
                is_owner=is_owner,
                context_id=str(params["contextId"]) if params.get("contextId") else None,
                state=str(params["status"]) if params.get("status") else None,
                limit=raw_limit if raw_limit is not None else 50,
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tasks": [r.to_a2a_task_dict() for r in recs]},
            }, None

        if method == "tasks/cancel":
            if not is_owner and not has_invoke_scope:
                return _err(-32003, "Forbidden: a2a:invoke scope required")
            tid = str(params.get("id") or params.get("taskId") or "").strip()
            rec, c_err = await asyncio.to_thread(
                store.cancel_task,
                tid,
                workspace_id=workspace_id,
                org_id=org_id,
                is_owner=is_owner,
            )
            if c_err == 403:
                return _err(-32003, "Forbidden: cross-tenant task access denied")
            if c_err == 404:
                return _err(-32001, "Task not found")
            if c_err == 409 or rec is None:
                return _err(-32002, "Task is already in terminal state")
            with self._lock:
                was_local = tid in self._running
            self.cancel_running_task(tid, task_rec=replace(rec, caller=caller))
            if not was_local:
                self._publish(tid, make_status_update_event(rec.task_id, rec.context_id, "canceled", final=True))
                self._publish(tid, None)
            return {"jsonrpc": "2.0", "id": req_id, "result": rec.to_a2a_task_dict()}, None

        if method == "tasks/resubscribe":
            if not is_owner and not (has_read_scope or has_invoke_scope):
                return _err(-32003, "Forbidden: a2a:read scope required")
            tid = str(params.get("id") or params.get("taskId") or "").strip()
            rec, g_err = await asyncio.to_thread(
                store.get_task,
                tid,
                workspace_id=workspace_id,
                org_id=org_id,
                is_owner=is_owner,
            )
            if g_err == 403:
                return _err(-32003, "Forbidden: cross-tenant task access denied")
            if rec is None:
                return _err(-32001, "Task not found")

            q = self.subscribe(rec.task_id)
            latest, _ = await asyncio.to_thread(
                store.get_task,
                rec.task_id,
                workspace_id=workspace_id,
                org_id=org_id,
                is_owner=is_owner,
            )
            snap_rec = latest or rec

            async def _resub_stream():
                try:
                    yield f"data: {json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': snap_rec.to_a2a_task_dict()})}\n\n"
                    if snap_rec.state in A2A_TERMINAL_STATES:
                        return
                    from openprogram.state.backend_adapter import distributed_coordination_enabled

                    with self._lock:
                        is_local = rec.task_id in self._running
                    if not is_local and distributed_coordination_enabled():
                        from openprogram.state.live_events import get_live_event_bus

                        bus = get_live_event_bus()
                        cluster_cursor = 0
                        idle_cycles = 0
                        while True:
                            batch = await asyncio.to_thread(
                                bus.replay, f"a2a:{rec.task_id}", after_seq=cluster_cursor, limit=100,
                            )
                            if batch:
                                idle_cycles = 0
                                for seq, env in batch:
                                    cluster_cursor = max(cluster_cursor, int(seq))
                                    data_doc = env.get("data") if isinstance(env.get("data"), dict) else {}
                                    if data_doc.get("terminal"):
                                        return
                                    ev = data_doc.get("event")
                                    if isinstance(ev, dict):
                                        yield f"data: {json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': ev})}\n\n"
                            else:
                                cur_rec, _ = await asyncio.to_thread(
                                    store.get_task,
                                    rec.task_id,
                                    workspace_id=workspace_id,
                                    org_id=org_id,
                                    is_owner=is_owner,
                                )
                                if cur_rec is not None and cur_rec.state in A2A_TERMINAL_STATES:
                                    return
                                await asyncio.sleep(0.25)
                                idle_cycles += 1
                                if idle_cycles >= 60:
                                    idle_cycles = 0
                                    yield ": keepalive\n\n"
                        return
                    while True:
                        try:
                            ev = await asyncio.wait_for(q.get(), timeout=15.0)
                        except TimeoutError:
                            yield ": keepalive\n\n"
                            continue
                        if ev is None:
                            break
                        yield f"data: {json.dumps({'jsonrpc': '2.0', 'id': req_id, 'result': ev})}\n\n"
                finally:
                    self.unsubscribe(rec.task_id, q)

            return None, _resub_stream()

        if method == "tasks/pushNotificationConfig/set":
            from openprogram.interfaces.a2a.client import A2AClientError, evaluate_a2a_url

            if not is_owner and not has_invoke_scope:
                return _err(-32003, "Forbidden: a2a:invoke scope required")
            tid = str(params.get("taskId") or params.get("id") or "").strip()
            cfg_raw = params.get("pushNotificationConfig") if isinstance(params.get("pushNotificationConfig"), dict) else params
            try:
                decision = await evaluate_a2a_url(
                    str(cfg_raw.get("url") or ""),
                    consumer="a2a_push_webhook",
                    method="POST",
                    allow_private=False,
                )
                safe_url = decision.normalized_url
            except (ValueError, PermissionError, A2AClientError) as exc:
                return _err(-32602, str(exc))
            auth_obj = cfg_raw.get("authentication") if isinstance(cfg_raw.get("authentication"), dict) else {}
            try:
                cfg, p_err = await asyncio.to_thread(
                    store.set_push_config,
                    tid,
                    url=safe_url,
                    token=str(cfg_raw.get("token") or "") or None,
                    auth_schemes=auth_obj.get("schemes") or (),
                    workspace_id=workspace_id,
                    org_id=org_id,
                    is_owner=is_owner,
                    config_id=str(cfg_raw.get("id") or "") or None,
                )
            except ValueError as exc:
                return _err(-32602, str(exc))
            if p_err == 403:
                return _err(-32003, "Forbidden: cross-tenant push config or task access denied")
            if cfg is None:
                return _err(-32001, "Task not found")
            return {"jsonrpc": "2.0", "id": req_id, "result": cfg.to_a2a_dict()}, None

        if method in {"tasks/pushNotificationConfig/get", "tasks/pushNotificationConfig/list"}:
            if not is_owner and not (has_read_scope or has_invoke_scope):
                return _err(-32003, "Forbidden: a2a:read scope required")
            tid = str(params.get("taskId") or params.get("id") or "").strip()
            cfgs, p_err = await asyncio.to_thread(
                store.list_push_configs,
                tid,
                workspace_id=workspace_id,
                org_id=org_id,
                is_owner=is_owner,
            )
            if p_err == 403:
                return _err(-32003, "Forbidden: cross-tenant task access denied")
            if p_err == 404:
                return _err(-32001, "Task not found")
            if method.endswith("/get"):
                target_cid = str(params.get("pushNotificationConfigId") or "").strip()
                found = next((c for c in cfgs if not target_cid or c.config_id == target_cid), None)
                if found is None:
                    return _err(-32001, "Push config not found")
                return {"jsonrpc": "2.0", "id": req_id, "result": found.to_a2a_dict()}, None
            return {"jsonrpc": "2.0", "id": req_id, "result": [c.to_a2a_dict() for c in cfgs]}, None

        if method == "tasks/pushNotificationConfig/delete":
            if not is_owner and not has_invoke_scope:
                return _err(-32003, "Forbidden: a2a:invoke scope required")
            tid = str(params.get("taskId") or params.get("id") or "").strip()
            cid = str(params.get("pushNotificationConfigId") or params.get("configId") or "").strip()
            deleted, p_err = await asyncio.to_thread(
                store.delete_push_config,
                tid,
                cid,
                workspace_id=workspace_id,
                org_id=org_id,
                is_owner=is_owner,
            )
            if p_err == 403:
                return _err(-32003, "Forbidden: cross-tenant task access denied")
            if p_err == 404:
                return _err(-32001, "Task not found")
            return {"jsonrpc": "2.0", "id": req_id, "result": {"deleted": bool(deleted)}}, None

        if method == "agent/getAuthenticatedExtendedCard":
            if not is_owner and not (has_read_scope or has_invoke_scope):
                return _err(-32003, "Forbidden: a2a:read scope required")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": build_agent_card(base_url=base_url, extended=True),
            }, None

        return _err(-32601, f"Method not found: {method}")


_SERVICE: A2AService | None = None
_SERVICE_LOCK = threading.Lock()


def get_a2a_service() -> A2AService:
    global _SERVICE
    with _SERVICE_LOCK:
        if _SERVICE is None:
            _SERVICE = A2AService()
        return _SERVICE


def reset_a2a_service() -> None:
    global _SERVICE
    with _SERVICE_LOCK:
        _SERVICE = None


def set_a2a_task_handler(handler: A2ATaskHandler | None) -> None:
    get_a2a_service().set_handler(handler)


__all__ = [
    "A2AService",
    "A2ATaskHandler",
    "get_a2a_service",
    "reset_a2a_service",
    "set_a2a_task_handler",
]
