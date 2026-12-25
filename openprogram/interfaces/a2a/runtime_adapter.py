"""Production A2A runtime adapter binding A2A tasks to canonical OpenProgram agent turns."""
from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
import hashlib
import logging
import secrets
import threading
import time
from typing import Any

from openprogram.interfaces.a2a.executor import A2ATaskHandler, get_a2a_service
from openprogram.interfaces.a2a.protocol import extract_text_from_message
from openprogram.state.protocols.a2a import A2ATaskRecord
from openprogram.state.authority import build_worker_authority

_log = logging.getLogger(__name__)
_PAUSED_TURNS_LOCK = threading.Lock()
_PAUSED_A2A_TURNS: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
_MAX_PAUSED_A2A_TURNS = 64
_PAUSED_A2A_TURN_TTL_S = 900.0


_TURN_AUTHORITY_FIELDS = (
    "speaker_kind",
    "speaker_id",
    "speaker_display",
    "principal_id",
    "authority_tier",
    "interaction",
)


def _a2a_session_id(
    workspace_id: str,
    context_id: str,
    *,
    org_id: str | None = None,
    principal_id: str | None = None,
) -> str:
    ws = str(workspace_id or "default").strip() or "default"
    ctx = str(context_id or "default").strip() or "default"
    org = str(org_id or "").strip()
    pr = str(principal_id or "").strip()
    digest = hashlib.sha256(f"{org}:{ws}:{pr}:{ctx}".encode("utf-8")).hexdigest()[:16]
    return f"a2a_{digest}"


def _build_a2a_authority(rec: A2ATaskRecord) -> dict[str, Any]:
    principal = str(rec.owner_principal_id or "").strip()
    if principal.startswith("owner/install/") and str(rec.workspace_id or "default") == "default":
        with contextlib.suppress(Exception):
            from openprogram.runtime.permissions.authority import owner_authority

            auth = owner_authority(principal)
            auth["workspace_id"] = rec.workspace_id
            if rec.org_id:
                auth["org_id"] = rec.org_id
            return auth
    return build_worker_authority(
        None,
        workspace_id=rec.workspace_id or "default",
        org_id=rec.org_id,
        fallback_principal=principal or f"a2a:{rec.workspace_id or 'default'}",
    )


def _extract_reply_text(result: Any, streamed_chunks: list[str]) -> str:
    if result is not None:
        final_txt = getattr(result, "final_text", None)
        if isinstance(final_txt, str) and final_txt.strip():
            return final_txt.strip()
        if isinstance(result, dict):
            for key in ("final_text", "text", "reply", "content"):
                val = result.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        elif isinstance(result, str) and result.strip():
            return result.strip()
    joined = "".join(streamed_chunks).strip()
    return joined


def _extract_data_part(message: dict[str, Any]) -> Any:
    for part in message.get("parts") or ():
        if isinstance(part, dict) and str(part.get("kind") or "").lower() == "data" and "data" in part:
            return part.get("data")
    return None


def _coerce_wait_answer(wait: Any, prompt_text: str, data_part: Any) -> tuple[bool, Any]:
    """Return ``(is_decline, answer_payload)`` matching ``DurableWaitStore`` rules."""
    kind = str(getattr(wait, "kind", "") or "")
    request = getattr(wait, "request", {}) or {}
    text = prompt_text.strip()
    low = text.lower()

    if kind == "approval":
        if isinstance(data_part, dict) and "answer" in data_part:
            ans = str(data_part.get("answer") or "").strip().lower()
            if ans in {"deny", "decline", "reject", "no", "false"}:
                return True, str(data_part.get("reason") or text or "declined")
            scope = str(data_part.get("scope") or "once")
            return False, {"answer": ans or "allow", "scope": scope}
        if low in {"deny", "decline", "reject", "no", "n", "false", "cancel"}:
            return True, text or "declined"
        return False, {"answer": "allow", "scope": "once"}

    if kind == "confirm":
        if isinstance(data_part, bool):
            return False, data_part
        if low in {"no", "n", "false", "0", "cancel", "取消", "否"}:
            return False, "no"
        if low in {"yes", "y", "true", "1", "ok", "确认", "是"}:
            return False, "yes"
        return False, True

    if kind == "form":
        if isinstance(data_part, dict):
            return False, data_part
        return False, {"value": text}

    if kind == "ask_many":
        questions = request.get("questions") if isinstance(request, dict) else None
        if isinstance(data_part, list):
            return False, data_part
        count = len(questions) if isinstance(questions, list) and questions else 1
        return False, [text] * count

    if kind == "secure_input":
        # Typed by the person into OpenProgram's own form; another agent's message never is.
        return True, "a protected form cannot be filled in over A2A"

    if kind == "human_takeover":
        if isinstance(data_part, dict):
            return False, data_part
        return False, {"action": "resume", "note": text}

    # Default: "ask" choice/free-text wait
    multi = bool(request.get("multi", False)) if isinstance(request, dict) else False
    if multi:
        if isinstance(data_part, list):
            return False, [str(x) for x in data_part]
        return False, [s.strip() for s in text.split(",") if s.strip()] or [text]
    return False, text


def _prune_paused_turns_locked(now: float) -> None:
    for tid in list(_PAUSED_A2A_TURNS.keys()):
        entry = _PAUSED_A2A_TURNS[tid]
        if (now - float(entry.get("created_at", 0.0))) > _PAUSED_A2A_TURN_TTL_S:
            _PAUSED_A2A_TURNS.pop(tid, None)
            cev = entry.get("cancel_ev")
            if cev is not None and hasattr(cev, "set"):
                cev.set()
    while len(_PAUSED_A2A_TURNS) > _MAX_PAUSED_A2A_TURNS:
        _tid, entry = _PAUSED_A2A_TURNS.popitem(last=False)
        cev = entry.get("cancel_ev")
        if cev is not None and hasattr(cev, "set"):
            cev.set()


def _consume_future_exc(fut: asyncio.Future[Any]) -> None:
    if fut.cancelled():
        return
    with contextlib.suppress(Exception):
        fut.exception()


def cancel_a2a_paused_turn(task_id: str, *, task_rec: Any = None) -> bool:
    """Cancel an A2A turn paused in ``input-required`` locally or via cross-worker forward."""
    with _PAUSED_TURNS_LOCK:
        entry = _PAUSED_A2A_TURNS.pop(task_id, None)
    if entry is None:
        if task_rec is None:
            return False
        return _decline_cross_worker_wait_sync(task_rec)
    cancel_ev = entry.get("cancel_ev")
    if cancel_ev is not None and hasattr(cancel_ev, "set"):
        cancel_ev.set()
    active_ref = entry.get("active_cancel_ref")
    if isinstance(active_ref, list) and active_ref and active_ref[0] is not None and hasattr(active_ref[0], "set"):
        active_ref[0].set()
    sid = str(entry.get("session_id") or "")
    if sid:
        with contextlib.suppress(Exception):
            from openprogram.runtime.execution.model import CommandKind
            from openprogram.runtime.execution.store.shared import default_store
            from openprogram.runtime.execution.waits import DurableWaitStore

            store = default_store()
            waits = DurableWaitStore(store)
            for w in waits.list_open(session_id=sid):
                ex = store.get_execution(w.execution_id)
                if ex is None:
                    continue
                waits.resolve_with_command(
                    command_id=f"a2a_cancel_{secrets.token_hex(6)}",
                    execution_id=w.execution_id,
                    expected_version=ex.status_version,
                    actor=entry.get("authority") or {"principal_id": "a2a", "authority_tier": "paired"},
                    kind=CommandKind.WAIT_DECLINE,
                    wait_id=w.wait_id,
                    generation=w.claim_generation,
                    answer="Task canceled",
                )
    turn_future = entry.get("turn_future")
    if turn_future is not None and hasattr(turn_future, "done"):
        with contextlib.suppress(Exception):
            turn_future.add_done_callback(_consume_future_exc)
        if not turn_future.done():
            with contextlib.suppress(Exception):
                turn_future.cancel()
    return True


def _decline_cross_worker_wait_sync(task_rec: Any) -> bool:
    """Best-effort decline of an open durable or cluster wait for a non-local paused A2A task."""
    meta = getattr(task_rec, "metadata", None)
    pending = meta.get("pending_wait") if isinstance(meta, dict) and isinstance(meta.get("pending_wait"), dict) else {}
    target_wid = str(pending.get("wait_id") or "").strip()
    sid = str(pending.get("session_id") or "").strip()
    if not sid and hasattr(task_rec, "workspace_id"):
        sid = _a2a_session_id(
            str(getattr(task_rec, "workspace_id", "default") or "default"),
            str(getattr(task_rec, "context_id", "default") or "default"),
            org_id=getattr(task_rec, "org_id", None),
            principal_id=getattr(task_rec, "owner_principal_id", None),
        )
    actor = _build_a2a_authority(task_rec) if isinstance(task_rec, A2ATaskRecord) else {
        "principal_id": "a2a",
        "authority_tier": "paired",
    }
    resolved = False
    with contextlib.suppress(Exception):
        from openprogram.runtime.execution.model import CommandKind
        from openprogram.runtime.execution.store.shared import default_store
        from openprogram.runtime.execution.waits import DurableWaitStore

        store = default_store()
        waits = DurableWaitStore(store)
        open_waits = waits.list_open(session_id=sid) if sid else []
        if target_wid:
            matched = waits.get_wait(target_wid)
            if matched is not None and matched not in open_waits:
                open_waits = [matched, *open_waits]
        for w in open_waits:
            if target_wid and w.wait_id != target_wid:
                continue
            ex = store.get_execution(w.execution_id)
            if ex is None:
                continue
            waits.resolve_with_command(
                command_id=f"a2a_cancel_{secrets.token_hex(6)}",
                execution_id=w.execution_id,
                expected_version=ex.status_version,
                actor=actor,
                kind=CommandKind.WAIT_DECLINE,
                wait_id=w.wait_id,
                generation=w.claim_generation,
                answer="Task canceled",
            )
            resolved = True
    if resolved:
        return True
    with contextlib.suppress(Exception):
        from openprogram.runtime.execution.store.distributed_wait_bridge import get_distributed_wait_bridge
        from openprogram.state.backend_adapter import distributed_coordination_enabled

        if not distributed_coordination_enabled():
            return False
        bridge = get_distributed_wait_bridge()
        cluster_wait = bridge.get_cluster_wait(target_wid) if target_wid else None
        if cluster_wait is None and sid:
            found = bridge.list_cluster_open_waits(session_id=sid)
            cluster_wait = found[0] if found else None
        if isinstance(cluster_wait, dict) and cluster_wait.get("wait_id"):
            wid = str(cluster_wait["wait_id"])
            bridge.forward_wait_resolution(
                wid,
                action="wait_decline",
                payload={
                    "wait_id": wid,
                    "execution_id": str(cluster_wait.get("execution_id") or pending.get("execution_id") or ""),
                    "answer": "Task canceled",
                },
                actor=actor,
                timeout_s=5.0,
            )
            return True
    return False


def _pick_matching_wait(open_waits: list[Any], target_wait_id: str) -> Any | None:
    if not open_waits:
        return None
    if target_wait_id:
        for w in open_waits:
            if str(getattr(w, "wait_id", "") or "") == target_wait_id:
                return w
    return open_waits[0]


def _resolve_open_wait_sync(
    *,
    session_id: str,
    prompt_text: str,
    data_part: Any,
    authority: dict[str, Any],
    task_metadata: dict[str, Any] | None = None,
) -> bool:
    import types

    from openprogram.runtime.execution.model import CommandKind
    from openprogram.runtime.execution.store.shared import default_store
    from openprogram.runtime.execution.waits import DurableWaitStore

    pending = (
        task_metadata.get("pending_wait")
        if isinstance(task_metadata, dict) and isinstance(task_metadata.get("pending_wait"), dict)
        else {}
    )
    target_wid = str(pending.get("wait_id") or "").strip()
    exec_store = default_store()
    wait_store = DurableWaitStore(exec_store)
    open_waits = wait_store.list_open(session_id=session_id)
    if target_wid and not any(str(w.wait_id) == target_wid for w in open_waits):
        direct = wait_store.get_wait(target_wid)
        if direct is not None and str(getattr(getattr(direct, "status", None), "value", getattr(direct, "status", ""))) == "open":
            open_waits = [direct, *open_waits]
    wait = _pick_matching_wait(open_waits, target_wid)
    if wait is not None:
        exec_rec = exec_store.get_execution(wait.execution_id)
        if exec_rec is not None:
            is_decline, answer_payload = _coerce_wait_answer(wait, prompt_text, data_part)
            wait_store.resolve_with_command(
                command_id=f"a2a_{secrets.token_hex(8)}",
                execution_id=wait.execution_id,
                expected_version=exec_rec.status_version,
                actor=authority,
                kind=CommandKind.WAIT_DECLINE if is_decline else CommandKind.WAIT_ANSWER,
                wait_id=wait.wait_id,
                generation=wait.claim_generation,
                answer=answer_payload,
            )
            return True

    with contextlib.suppress(Exception):
        from openprogram.runtime.execution.store.distributed_wait_bridge import get_distributed_wait_bridge
        from openprogram.state.backend_adapter import distributed_coordination_enabled

        if not distributed_coordination_enabled():
            return False
        bridge = get_distributed_wait_bridge()
        cluster_wait = bridge.get_cluster_wait(target_wid) if target_wid else None
        if cluster_wait is None:
            cluster_waits = bridge.list_cluster_open_waits(session_id=session_id)
            cluster_wait = cluster_waits[0] if cluster_waits else None
        if not isinstance(cluster_wait, dict) or not cluster_wait.get("wait_id"):
            return False
        wid = str(cluster_wait["wait_id"])
        wait_stub = types.SimpleNamespace(
            wait_id=wid,
            kind=str(cluster_wait.get("kind") or ""),
            request=cluster_wait.get("request") if isinstance(cluster_wait.get("request"), dict) else {},
        )
        is_decline, answer_payload = _coerce_wait_answer(wait_stub, prompt_text, data_part)
        bridge.forward_wait_resolution(
            wid,
            action="wait_decline" if is_decline else "wait_answer",
            payload={
                "wait_id": wid,
                "execution_id": str(cluster_wait.get("execution_id") or pending.get("execution_id") or ""),
                "answer": answer_payload,
            },
            actor=authority,
            timeout_s=5.0,
        )
        return True
    return False


def build_runtime_a2a_handler() -> A2ATaskHandler:
    """Build the production A2A handler executing turns via ``CanonicalAgentAdapter``."""

    async def _handle_a2a_task(rec: A2ATaskRecord, message: dict[str, Any]) -> dict[str, Any]:
        prompt_text = extract_text_from_message(message).strip()
        data_part = _extract_data_part(message)
        if not prompt_text and data_part is None:
            raise ValueError("A2A task message contains no executable text or data content")

        session_id = _a2a_session_id(
            rec.workspace_id,
            rec.context_id,
            org_id=rec.org_id,
            principal_id=rec.owner_principal_id,
        )
        authority = _build_a2a_authority(rec)
        loop = asyncio.get_running_loop()

        async def _await_or_pause(
            turn_future: asyncio.Future[Any],
            wait_signal_ref: list[Any],
            cancel_ev: threading.Event,
            active_cancel_ref: list[Any],
            streamed_chunks: list[str],
            *,
            prearmed_wait_fut: asyncio.Future[dict[str, Any]] | None = None,
        ) -> dict[str, Any]:
            if prearmed_wait_fut is not None:
                wait_fut = prearmed_wait_fut
            else:
                buffered: list[dict[str, Any]] = wait_signal_ref[2]
                if buffered:
                    wait_info = buffered.pop(0)
                    now = time.monotonic()
                    with _PAUSED_TURNS_LOCK:
                        _prune_paused_turns_locked(now)
                        turn_future.add_done_callback(_consume_future_exc)
                        _PAUSED_A2A_TURNS[rec.task_id] = {
                            "turn_future": turn_future,
                            "cancel_ev": cancel_ev,
                            "active_cancel_ref": active_cancel_ref,
                            "streamed_chunks": streamed_chunks,
                            "wait_signal_ref": wait_signal_ref,
                            "session_id": session_id,
                            "authority": authority,
                            "created_at": now,
                        }
                    return {
                        "kind": "input-required",
                        "wait_id": wait_info.get("wait_id"),
                        "pending_wait": wait_info.get("pending_wait"),
                        "message": wait_info["message"],
                    }
                wait_fut = loop.create_future()
                wait_signal_ref[0] = loop
                wait_signal_ref[1] = wait_fut
            try:
                done, _pending = await asyncio.wait(
                    {turn_future, wait_fut},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            except asyncio.CancelledError:
                cancel_ev.set()
                active_cancel = active_cancel_ref[0]
                if active_cancel is not None and active_cancel is not cancel_ev and hasattr(active_cancel, "set"):
                    active_cancel.set()
                if not turn_future.done():
                    turn_future.cancel()
                raise

            if wait_fut in done and not turn_future.done():
                wait_info = wait_fut.result()
                now = time.monotonic()
                with _PAUSED_TURNS_LOCK:
                    _prune_paused_turns_locked(now)
                    turn_future.add_done_callback(_consume_future_exc)
                    _PAUSED_A2A_TURNS[rec.task_id] = {
                        "turn_future": turn_future,
                        "cancel_ev": cancel_ev,
                        "active_cancel_ref": active_cancel_ref,
                        "streamed_chunks": streamed_chunks,
                        "wait_signal_ref": wait_signal_ref,
                        "session_id": session_id,
                        "authority": authority,
                        "created_at": now,
                    }
                return {
                    "kind": "input-required",
                    "wait_id": wait_info.get("wait_id"),
                    "pending_wait": wait_info.get("pending_wait"),
                    "message": wait_info["message"],
                }

            with _PAUSED_TURNS_LOCK:
                _PAUSED_A2A_TURNS.pop(rec.task_id, None)
            turn_res = turn_future.result()
            if getattr(turn_res, "failed", False) is True:
                err_detail = str(getattr(turn_res, "error", None) or "agent turn failed").strip()
                raise RuntimeError(err_detail)
            reply_text = _extract_reply_text(turn_res, streamed_chunks)
            if not reply_text:
                raise RuntimeError("agent turn completed without an assistant response")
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

        with _PAUSED_TURNS_LOCK:
            paused = _PAUSED_A2A_TURNS.get(rec.task_id)

        prearmed_wait_fut: asyncio.Future[dict[str, Any]] | None = None
        if paused is not None and not paused["turn_future"].done():
            # Pre-arm the next wait future BEFORE resolving the current wait so consecutive waits cannot race.
            prearmed_wait_fut = loop.create_future()
            paused["wait_signal_ref"][0] = loop
            paused["wait_signal_ref"][1] = prearmed_wait_fut

        resolved_wait = await asyncio.to_thread(
            _resolve_open_wait_sync,
            session_id=session_id,
            prompt_text=prompt_text,
            data_part=data_part,
            authority=authority,
            task_metadata=rec.metadata,
        )
        if paused is None and resolved_wait:
            return {"kind": "resumed-remotely", "wait_resolved": True}
        if paused is not None:
            turn_future = paused["turn_future"]
            if not turn_future.done():
                return await _await_or_pause(
                    turn_future,
                    paused["wait_signal_ref"],
                    paused["cancel_ev"],
                    paused["active_cancel_ref"],
                    paused["streamed_chunks"],
                    prearmed_wait_fut=prearmed_wait_fut,
                )
            with _PAUSED_TURNS_LOCK:
                _PAUSED_A2A_TURNS.pop(rec.task_id, None)
            if resolved_wait:
                turn_res = turn_future.result()
                if getattr(turn_res, "failed", False) is True:
                    raise RuntimeError(str(getattr(turn_res, "error", None) or "agent turn failed").strip())
                reply_text = _extract_reply_text(turn_res, paused["streamed_chunks"]) or "Input accepted."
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

        turn_authority = {k: authority[k] for k in _TURN_AUTHORITY_FIELDS if k in authority}
        user_msg_id = f"a2a_{rec.task_id[:16]}_{secrets.token_hex(4)}"
        svc = get_a2a_service()
        cancel_ev = threading.Event()
        active_cancel_ref: list[Any] = [None]
        streamed_chunks: list[str] = []
        last_status_at = [0.0]
        wait_signal_ref: list[Any] = [loop, None, []]

        def _resolve_wait_signal(payload: dict[str, Any]) -> None:
            sig_loop = wait_signal_ref[0]
            if sig_loop is None:
                return

            def _set_if_pending() -> None:
                cur_fut = wait_signal_ref[1]
                if cur_fut is not None and not cur_fut.done():
                    cur_fut.set_result(payload)
                else:
                    wait_signal_ref[2].append(payload)

            with contextlib.suppress(Exception):
                sig_loop.call_soon_threadsafe(_set_if_pending)

        def _on_runtime_event(ev: dict[str, Any]) -> None:
            if not isinstance(ev, dict):
                return
            etype = str(ev.get("type") or "")
            data = ev.get("data") if isinstance(ev.get("data"), dict) else ev
            if etype in {"question.asked", "permission.asked"}:
                wait_id = str(data.get("id") or data.get("wait_id") or "")
                execution_id = str(data.get("execution_id") or ev.get("execution_id") or "")
                q_text = str(
                    data.get("prompt")
                    or data.get("question")
                    or data.get("title")
                    or "Additional input required to continue."
                ).strip()
                questions = data.get("questions")
                if isinstance(questions, list) and questions and isinstance(questions[0], dict):
                    q_first = questions[0]
                    q_text = str(q_first.get("question") or q_first.get("header") or q_text).strip()
                pending_wait = {
                    "wait_id": wait_id,
                    "session_id": session_id,
                    "execution_id": execution_id,
                }
                prompt_msg: dict[str, Any] = {
                    "kind": "message",
                    "messageId": f"msg_{secrets.token_urlsafe(8)}",
                    "role": "agent",
                    "parts": [{"kind": "text", "text": q_text[:2000]}],
                    "metadata": {
                        "wait_id": wait_id,
                        "session_id": session_id,
                        "execution_id": execution_id,
                        "event_type": etype,
                    },
                }
                _resolve_wait_signal(
                    {"wait_id": wait_id, "pending_wait": pending_wait, "message": prompt_msg}
                )
                return
            chunk = ""
            if etype in {"text_delta", "assistant.delta", "message.delta"}:
                raw_d = data.get("delta") or data.get("text")
                if isinstance(raw_d, str) and raw_d:
                    streamed_chunks.append(raw_d)
                    chunk = raw_d
            elif etype in {"tool_start", "tool.call", "status"}:
                tool_name = str(data.get("tool") or data.get("name") or data.get("status") or "").strip()
                if tool_name:
                    chunk = f"Running {tool_name}"
            if chunk:
                now = time.monotonic()
                if (now - last_status_at[0]) >= 0.35:
                    last_status_at[0] = now
                    with contextlib.suppress(Exception):
                        svc.publish_status(rec.task_id, rec.context_id, chunk[:240], state="working")

        def _run_sync_turn() -> Any:
            from openprogram.runtime.agent.turns.request import TurnRequest
            from openprogram.runtime.context.session_database import default_db
            from openprogram.runtime.conversation.production_driver import CanonicalAgentAdapter
            from openprogram.runtime.conversation.run_control import run_slot
            from openprogram.runtime.conversation.turn_runtime import process_user_turn
            from openprogram.runtime.permissions.rule import load_merged_rules

            db = default_db()
            existing = db.get_session(session_id)
            if existing is None:
                db.create_session(
                    session_id,
                    "main",
                    title=f"A2A {rec.context_id}"[:80],
                    source="a2a",
                    project_id=rec.workspace_id,
                )
            elif str(existing.get("project_id") or "") != str(rec.workspace_id or ""):
                raise PermissionError(f"A2A session {session_id} workspace mismatch")
            agent_id = (
                str(existing.get("agent_id") or "main")
                if isinstance(existing, dict) and existing.get("agent_id")
                else "main"
            )
            if not run_slot.reserve(session_id, user_msg_id):
                raise RuntimeError(f"A2A context session {session_id} is busy")
            try:
                req = TurnRequest(
                    session_id=session_id,
                    user_text=prompt_text,
                    agent_id=agent_id,
                    source="a2a",
                    permission_mode="ask",
                    permission_rules=load_merged_rules(session_id),
                    user_msg_id=user_msg_id,
                    **turn_authority,
                )

                def _turn_runner(*, request: Any, cancel_event: Any = None) -> Any:
                    eff_cancel = cancel_event if cancel_event is not None else cancel_ev
                    active_cancel_ref[0] = eff_cancel
                    if cancel_ev.is_set() and eff_cancel is not cancel_ev and hasattr(eff_cancel, "set"):
                        eff_cancel.set()
                    return process_user_turn(
                        request,
                        on_event=_on_runtime_event,
                        cancel_event=eff_cancel,
                    )

                adapter = CanonicalAgentAdapter(
                    turn_runner=_turn_runner,
                    event_sink=_on_runtime_event,
                )
                admission = adapter.admit(
                    req,
                    trusted_actor=authority,
                    user_message_id=user_msg_id,
                    config_snapshot_ref=f"a2a:{rec.task_id}",
                )
                activated = asyncio.run(adapter.activate(admission))
                return activated[1] if activated is not None else None
            finally:
                run_slot.release(session_id, user_msg_id)

        turn_future = asyncio.wrap_future(loop.run_in_executor(None, _run_sync_turn), loop=loop)
        return await _await_or_pause(turn_future, wait_signal_ref, cancel_ev, active_cancel_ref, streamed_chunks)

    return _handle_a2a_task


__all__ = ["build_runtime_a2a_handler", "cancel_a2a_paused_turn"]
