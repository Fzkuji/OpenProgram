"""Live token-by-token cross-computer turn streaming and mirror fanout for unified multi-computer UX."""
from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass, field
import hashlib
import inspect
import json
import logging
import secrets
import threading
import time
from typing import TYPE_CHECKING, Any, Awaitable, Callable

import httpx

if TYPE_CHECKING:
    from openprogram.operations.mesh.coordinator import MeshCoordinator

_log = logging.getLogger(__name__)

_MAX_FRAMES_PER_STREAM = 2048
_MAX_BUFFERED_STREAMS = 256
_MAX_STREAM_SUBS = 64
_VALID_FRAME_TYPES = frozenset(
    {
        "start",
        "delta",
        "thinking",
        "tool_start",
        "tool_end",
        "diff",
        "wait",
        "done",
        "error",
    }
)

LocalStreamEmitter = Callable[[str, dict[str, Any]], Awaitable[None]]
LocalStreamHandler = Callable[
    [str, str, str | None, LocalStreamEmitter],
    Awaitable[str | None] | str | None,
]
StreamFrameHook = Callable[[dict[str, Any]], Awaitable[None] | None]


@dataclass
class StreamFrame:
    """Single ordered execution frame streamed live across paired computers."""

    stream_id: str
    session_id: str
    seq: int
    frame_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    origin_node_id: str = ""
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stream_id": self.stream_id,
            "session_id": self.session_id,
            "seq": self.seq,
            "frame_type": self.frame_type,
            "payload": dict(self.payload),
            "origin_node_id": self.origin_node_id,
            "created_at": self.created_at,
        }


def _scrub_frame_payload(payload: dict[str, Any]) -> dict[str, Any]:
    from openprogram.operations.mesh.session_sync import _scrub_mesh_text

    out: dict[str, Any] = {}
    for k, v in payload.items():
        if isinstance(v, str):
            clean, _ = _scrub_mesh_text(v)
            out[k] = clean
        elif isinstance(v, dict):
            out[k] = _scrub_frame_payload(v)
        elif isinstance(v, list):
            out[k] = [
                _scrub_mesh_text(item)[0]
                if isinstance(item, str)
                else (_scrub_frame_payload(item) if isinstance(item, dict) else item)
                for item in v
            ]
        else:
            out[k] = v
    return out


class MeshTurnStreamBroker:
    """Thread- and loop-safe ring buffer + live SSE/WebSocket fanout for cross-node turns."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._streams: dict[str, dict[str, Any]] = {}
        self._stream_order: deque[str] = deque()
        self._session_streams: dict[str, deque[str]] = {}
        self._subs: dict[
            str,
            dict[str, tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any] | None]]],
        ] = {}
        self._session_subs: dict[
            str,
            dict[str, tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any] | None]]],
        ] = {}
        self._mirror_streams: dict[tuple[str, str], str] = {}
        self._mirror_lock = threading.Lock()
        self._session_rings: dict[str, deque[dict[str, Any]]] = {}
        self._session_next_seq: dict[str, int] = {}

    def open_stream(
        self,
        session_id: str,
        *,
        stream_id: str | None = None,
        origin_node_id: str = "",
    ) -> str:
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id is required")
        stid = str(stream_id or "").strip() or f"mstr_{secrets.token_urlsafe(12)}"
        with self._lock:
            if stid not in self._streams:
                while len(self._stream_order) >= _MAX_BUFFERED_STREAMS:
                    oldest = self._stream_order.popleft()
                    old_rec = self._streams.pop(oldest, None)
                    self._subs.pop(oldest, None)
                    if old_rec is not None:
                        old_sid = str(old_rec.get("session_id") or "")
                        if old_sid in self._session_streams:
                            try:
                                self._session_streams[old_sid].remove(oldest)
                            except ValueError:
                                pass
                            if not self._session_streams[old_sid]:
                                self._session_streams.pop(old_sid, None)
                self._stream_order.append(stid)
                self._streams[stid] = {
                    "stream_id": stid,
                    "session_id": sid,
                    "origin_node_id": str(origin_node_id or "").strip(),
                    "next_seq": 1,
                    "frames": deque(maxlen=_MAX_FRAMES_PER_STREAM),
                    "closed": False,
                }
                ss = self._session_streams.setdefault(sid, deque(maxlen=64))
                ss.append(stid)
        return stid

    def _deliver(
        self,
        subs: list[tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any] | None]]],
        item: dict[str, Any] | None,
    ) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        for lp, q in subs:
            if lp is not None and not lp.is_closed() and lp is not running:
                try:
                    lp.call_soon_threadsafe(self._put_drop, q, item)
                except RuntimeError:
                    _log.debug("stream subscriber loop closed", exc_info=True)
            else:
                self._put_drop(q, item)

    @staticmethod
    def _put_drop(q: asyncio.Queue[dict[str, Any] | None], item: dict[str, Any] | None) -> None:
        try:
            q.put_nowait(item)
        except asyncio.QueueFull:
            _log.debug("mesh turn stream subscriber queue full; dropping frame")

    def publish(
        self,
        stream_id: str,
        frame_type: str,
        payload: dict[str, Any] | None = None,
        *,
        origin_node_id: str = "",
    ) -> StreamFrame:
        ft = str(frame_type or "delta").strip().lower()
        if ft not in _VALID_FRAME_TYPES:
            ft = "delta"
        clean_payload = _scrub_frame_payload(dict(payload or {}))
        with self._lock:
            rec = self._streams.get(stream_id)
            if rec is None:
                raise KeyError(f"unknown stream {stream_id!r}")
            seq = int(rec["next_seq"])
            rec["next_seq"] = seq + 1
            frame = StreamFrame(
                stream_id=stream_id,
                session_id=str(rec["session_id"]),
                seq=seq,
                frame_type=ft,
                payload=clean_payload,
                origin_node_id=str(origin_node_id or rec.get("origin_node_id") or "").strip(),
            )
            doc = frame.to_dict()
            sid_key = str(rec["session_id"])
            sess_seq = int(self._session_next_seq.get(sid_key, 1))
            self._session_next_seq[sid_key] = sess_seq + 1
            doc["session_seq"] = sess_seq
            doc["ts"] = time.time()
            rec["frames"].append(doc)
            if len(self._session_rings) >= 256 and sid_key not in self._session_rings:
                oldest_sid = next(iter(self._session_rings))
                self._session_rings.pop(oldest_sid, None)
            if len(self._session_next_seq) >= 8192 and sid_key not in self._session_next_seq:
                self._session_next_seq.pop(next(iter(self._session_next_seq)), None)
            s_ring = self._session_rings.setdefault(sid_key, deque(maxlen=512))
            s_ring.append(doc)
            subs = list((self._subs.get(stream_id) or {}).values())
            sess_subs = list((self._session_subs.get(sid_key) or {}).values())
        if sess_subs:
            subs = [*subs, *sess_subs]
        self._deliver(subs, doc)
        return frame

    def subscribe_session(
        self,
        session_id: str,
    ) -> tuple[str, asyncio.Queue[dict[str, Any] | None]]:
        """Attach a follow-mode subscriber receiving live mirrored frames for *session_id*."""
        sid = str(session_id or "").strip()
        if not sid:
            raise ValueError("session_id is required")
        sub_id = f"ssub_{secrets.token_hex(6)}"
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=512)
        try:
            lp: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            lp = None
        with self._lock:
            bucket = self._session_subs.setdefault(sid, {})
            if len(bucket) >= _MAX_STREAM_SUBS:
                oldest_key = next(iter(bucket))
                bucket.pop(oldest_key, None)
            bucket[sub_id] = (lp, q)
        return sub_id, q

    def unsubscribe_session(self, session_id: str, sub_id: str) -> None:
        sid = str(session_id or "").strip()
        with self._lock:
            bucket = self._session_subs.get(sid)
            if bucket is not None:
                bucket.pop(sub_id, None)
                if not bucket:
                    self._session_subs.pop(sid, None)

    def has_session_followers(self, session_id: str) -> bool:
        """Fast check whether *session_id* has live stream or follow-mode subscribers."""
        sid = str(session_id or "").strip()
        if not sid:
            return False
        with self._lock:
            if self._session_subs.get(sid):
                return True
            stids = self._session_streams.get(sid)
            if stids:
                for stid in stids:
                    if self._subs.get(stid):
                        return True
        return False

    def mirror_local_chat_response(
        self,
        session_id: str,
        msg_id: str,
        response: dict[str, Any],
        *,
        origin_node_id: str = "local",
    ) -> StreamFrame | None:
        """Non-blocking mirror of a local turn's live event into ``MeshTurnStreamBroker`` when followers exist."""
        sid = str(session_id or "").strip()
        mid = str(msg_id or "").strip()
        if not sid or not mid or not isinstance(response, dict):
            return None
        if not self.has_session_followers(sid):
            return None
        mkey = (sid, mid)
        with self._mirror_lock:
            stid = self._mirror_streams.get(mkey)
            if stid is None:
                m_digest = hashlib.sha256(f"{sid}\x00{mid}".encode("utf-8")).hexdigest()[:20]
                stid = self.open_stream(sid, stream_id=f"mirror_{m_digest}", origin_node_id=origin_node_id)
                if len(self._mirror_streams) >= _MAX_BUFFERED_STREAMS:
                    oldest = next(iter(self._mirror_streams))
                    self._mirror_streams.pop(oldest, None)
                self._mirror_streams[mkey] = stid
                self.publish(stid, "start", {"msg_id": mid, "mirrored": True}, origin_node_id=origin_node_id)

        ev_type = str(response.get("type") or "").strip().lower()
        if ev_type in {"error", "turn_error"} or (ev_type == "status" and bool(response.get("error"))):
            with self._mirror_lock:
                self._mirror_streams.pop(mkey, None)
            return self.close_stream(
                stid,
                final_text=str(response.get("reply_text") or response.get("text") or ""),
                error=str(response.get("error") or response.get("message") or "turn_error"),
                origin_node_id=origin_node_id,
            )
        if ev_type in {"done", "turn_end", "finished", "complete", "result"} or (
            ev_type == "status" and bool(response.get("stopped"))
        ):
            with self._mirror_lock:
                self._mirror_streams.pop(mkey, None)
            return self.close_stream(
                stid,
                final_text=str(response.get("reply_text") or response.get("content") or response.get("text") or ""),
                origin_node_id=origin_node_id,
            )
        if ev_type in {"thinking", "reasoning", "thinking_delta"}:
            return self.publish(
                stid,
                "thinking",
                {"text": str(response.get("text") or response.get("thinking") or ""), "msg_id": mid},
                origin_node_id=origin_node_id,
            )
        if ev_type in {"tool_use", "tool_start", "tool_call"}:
            return self.publish(
                stid,
                "tool_start",
                {"tool": str(response.get("name") or response.get("tool") or ""), "msg_id": mid},
                origin_node_id=origin_node_id,
            )
        if ev_type in {"tool_result", "tool_end"}:
            return self.publish(
                stid,
                "tool_end",
                {"tool": str(response.get("name") or response.get("tool") or ""), "msg_id": mid},
                origin_node_id=origin_node_id,
            )
        if ev_type in {"text", "text_delta", "delta"} or isinstance(response.get("text"), str):
            return self.publish(
                stid,
                "delta",
                {"text": str(response.get("text") or ""), "msg_id": mid},
                origin_node_id=origin_node_id,
            )
        return self.publish(stid, "delta", dict(response), origin_node_id=origin_node_id)

    def close_stream(
        self,
        stream_id: str,
        *,
        final_text: str = "",
        error: str | None = None,
        origin_node_id: str = "",
    ) -> StreamFrame:
        if error is not None:
            frame = self.publish(
                stream_id,
                "error",
                {"error": str(error), "reply_text": str(final_text or "")},
                origin_node_id=origin_node_id,
            )
        else:
            frame = self.publish(
                stream_id,
                "done",
                {"reply_text": str(final_text or "")},
                origin_node_id=origin_node_id,
            )
        with self._lock:
            rec = self._streams.get(stream_id)
            if rec is not None:
                rec["closed"] = True
            subs = list((self._subs.get(stream_id) or {}).values())
        self._deliver(subs, None)
        return frame

    def replay(self, stream_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            rec = self._streams.get(stream_id)
            if rec is None:
                return []
            return [dict(f) for f in rec["frames"] if int(f.get("seq") or 0) > after_seq]

    def replay_session(self, session_id: str, *, after_seq: int = 0) -> list[dict[str, Any]]:
        sid = str(session_id or "").strip()
        with self._lock:
            stids = list(self._session_streams.get(sid) or ())
            if not stids:
                return []
            latest = self._streams.get(stids[-1])
            if latest is None:
                return []
            return [dict(f) for f in latest["frames"] if int(f.get("seq") or 0) > after_seq]

    def latest_stream_id(self, session_id: str) -> str | None:
        sid = str(session_id or "").strip()
        with self._lock:
            stids = self._session_streams.get(sid)
            return stids[-1] if stids else None

    def latest_session_seq(self, session_id: str) -> int:
        sid = str(session_id or "").strip()
        with self._lock:
            return max(0, int(self._session_next_seq.get(sid, 1)) - 1)

    def replay_since(
        self,
        session_id: str,
        *,
        after_seq: int = 0,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        """Return bounded catch-up frames across turns for ``session_id`` with ``session_seq > after_seq``."""
        sid = str(session_id or "").strip()
        cutoff = max(0, int(after_seq))
        eff_limit = max(1, min(512, int(limit)))
        with self._lock:
            ring = self._session_rings.get(sid)
            if not ring:
                return []
            out = [dict(f) for f in ring if int(f.get("session_seq") or 0) > cutoff]
            return out[-eff_limit:]

    def subscribe(
        self,
        stream_id: str,
    ) -> tuple[str, asyncio.Queue[dict[str, Any] | None]]:
        sub_id = f"sub_{secrets.token_hex(6)}"
        q: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=512)
        try:
            lp: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            lp = None
        with self._lock:
            bucket = self._subs.setdefault(stream_id, {})
            if len(bucket) >= _MAX_STREAM_SUBS:
                oldest_key = next(iter(bucket))
                bucket.pop(oldest_key, None)
            bucket[sub_id] = (lp, q)
        return sub_id, q

    def unsubscribe(self, stream_id: str, sub_id: str) -> None:
        with self._lock:
            bucket = self._subs.get(stream_id)
            if bucket is not None:
                bucket.pop(sub_id, None)

    @staticmethod
    def _check_continuity_lease(
        coord: MeshCoordinator,
        session_id: str,
        *,
        origin_node_id: str,
        force_takeover: bool,
    ) -> None:
        if force_takeover:
            return
        from openprogram.operations.mesh.continuity import MeshContinuityHub

        st = coord.store()
        ident = st.get_identity()
        hub = MeshContinuityHub(store=st)
        lease = hub.get_lease(session_id)
        if lease is None:
            return
        holder = str(lease.holder_node_id or "").strip()
        if not holder or holder in {ident.node_id, origin_node_id}:
            return
        peer = st.get_peer(holder)
        if peer is not None and not st.is_revoked(holder) and peer.status == "online":
            raise PermissionError(f"session_lease_held_by_peer:{holder}")

    async def stream_local_turn(
        self,
        coord: MeshCoordinator,
        *,
        session_id: str,
        content: str,
        project_id: str | None = None,
        client_msg_id: str | None = None,
        origin_node_id: str | None = None,
        force_takeover: bool = False,
        on_frame: StreamFrameHook | None = None,
    ) -> dict[str, Any]:
        from openprogram.operations.mesh.session_sync import (
            _scrub_mesh_text,
            hydrate_mesh_session_into_store,
        )

        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        sid = str(session_id or "").strip()
        text = str(content or "")
        if not sid or not text.strip():
            raise ValueError("session_id and non-empty content are required")
        orig_nid = str(origin_node_id or ident.node_id).strip() or ident.node_id
        cid = str(client_msg_id or "").strip() or f"mmsg_{secrets.token_urlsafe(12)}"

        async def _emit_callback(doc: dict[str, Any]) -> None:
            if on_frame is not None:
                res = on_frame(doc)
                if inspect.isawaitable(res):
                    await res

        existing = await asyncio.to_thread(st.get_message, cid)
        if existing is not None:
            stid = self.open_stream(sid, origin_node_id=ident.node_id)
            f0 = self.publish(stid, "start", {"deduplicated": True}, origin_node_id=ident.node_id)
            await _emit_callback(f0.to_dict())
            reply_txt = str(existing.get("reply_text") or "")
            if reply_txt:
                f1 = self.publish(stid, "delta", {"text": reply_txt}, origin_node_id=ident.node_id)
                await _emit_callback(f1.to_dict())
            fd = self.close_stream(stid, final_text=reply_txt, origin_node_id=ident.node_id)
            await _emit_callback(fd.to_dict())
            return {
                "stream_id": stid,
                "session_id": sid,
                "status": str(existing.get("status") or "delivered"),
                "deduplicated": True,
                "reply_text": reply_txt,
                "frames": self.replay(stid),
                "message": existing,
            }

        await asyncio.to_thread(
            self._check_continuity_lease,
            coord,
            sid,
            origin_node_id=orig_nid,
            force_takeover=force_takeover,
        )

        stid = self.open_stream(sid, origin_node_id=ident.node_id)
        f_start = self.publish(
            stid,
            "start",
            {"session_id": sid, "project_id": project_id or "default", "origin_node_id": orig_nid},
            origin_node_id=ident.node_id,
        )
        await _emit_callback(f_start.to_dict())

        reply_chunks: list[str] = []

        async def _emit(frame_type: str, payload: dict[str, Any] | None = None) -> None:
            p = dict(payload or {})
            if frame_type == "delta" and isinstance(p.get("text"), str):
                reply_chunks.append(p["text"])
            fr = self.publish(stid, frame_type, p, origin_node_id=ident.node_id)
            await _emit_callback(fr.to_dict())

        try:
            stream_handler = coord.get_local_stream_handler()
            if stream_handler is not None:
                ret = stream_handler(sid, text, project_id, _emit)
                if inspect.isawaitable(ret):
                    ret = await ret
                final_reply = str(ret) if isinstance(ret, str) and ret else "".join(reply_chunks)
                if final_reply and not reply_chunks:
                    await _emit("delta", {"text": final_reply})
            else:
                basic_handler = coord._get_local_handler()
                ret = basic_handler(sid, text, project_id)
                if inspect.isawaitable(ret):
                    ret = await ret
                final_reply = str(ret or "")
                if final_reply:
                    await _emit("delta", {"text": final_reply})
        except Exception as exc:
            err_frame = self.close_stream(
                stid,
                final_text="".join(reply_chunks),
                error=str(exc) or exc.__class__.__name__,
                origin_node_id=ident.node_id,
            )
            await _emit_callback(err_frame.to_dict())
            raise

        clean_content, _ = _scrub_mesh_text(text)
        clean_reply, _ = _scrub_mesh_text(final_reply)
        done_frame = self.close_stream(stid, final_text=clean_reply, origin_node_id=ident.node_id)
        await _emit_callback(done_frame.to_dict())

        rec, created = await asyncio.to_thread(
            st.record_message,
            cid,
            session_id=sid,
            owner_node_id=ident.node_id,
            origin_node_id=orig_nid,
            role="user",
            content=clean_content,
            status="delivered",
            reply_text=clean_reply,
            mesh_project_id=f"{ident.node_id}:{project_id}" if project_id and ":" not in project_id else project_id,
        )
        ss = coord.get_session_store()
        if ss is not None:
            await asyncio.to_thread(
                hydrate_mesh_session_into_store,
                sid,
                mesh_store=st,
                session_store=ss,
            )
        if created:
            await coord.broadcast_event_to_peers(
                {
                    "type": "mesh.message_delivered",
                    "session_id": sid,
                    "owner_node_id": ident.node_id,
                    "message": rec,
                },
                required_permission="send_messages",
            )
        try:
            coord.schedule_session_export(sid, delay_s=0.15, push_continuity=True)
        except Exception:
            _log.debug("scheduled session export skipped for %s", sid, exc_info=True)
        frames = self.replay(stid)
        return {
            "stream_id": stid,
            "session_id": sid,
            "status": "delivered",
            "deduplicated": not created,
            "reply_text": clean_reply,
            "frames": frames,
            "frames_count": len(frames),
            "message": rec,
        }

    async def dispatch_streaming_turn(
        self,
        coord: MeshCoordinator,
        *,
        session_id: str,
        content: str,
        target_node_id: str | None = None,
        project_id: str | None = None,
        client_msg_id: str | None = None,
        visited_path: tuple[str, ...] = (),
        origin_node_id: str | None = None,
        force_takeover: bool = False,
        on_frame: StreamFrameHook | None = None,
    ) -> dict[str, Any]:
        from openprogram.operations.mesh.coordinator import (
            MESH_PATH_HEADER,
            _MAX_HOPS,
            _assert_safe_mesh_route_dns,
            MeshCoordinatorError,
        )
        from openprogram.operations.mesh.session_sync import (
            _scrub_mesh_text,
            hydrate_mesh_session_into_store,
        )

        st = coord.store()
        ident = await asyncio.to_thread(st.get_identity)
        if ident.node_id in visited_path or len(visited_path) >= _MAX_HOPS:
            raise MeshCoordinatorError("forwarding loop detected in X-OpenProgram-Mesh-Path")

        sid = str(session_id or "").strip()
        text = str(content or "")
        if not sid or not text.strip():
            raise MeshCoordinatorError("session_id and non-empty content are required")
        cid = str(client_msg_id or "").strip() or f"mmsg_{secrets.token_urlsafe(12)}"
        orig_nid = str(origin_node_id or ident.node_id).strip() or ident.node_id

        owner_nid = str(target_node_id or "").strip() or (await asyncio.to_thread(st.resolve_session_owner, sid))
        if not owner_nid and project_id and ":" in project_id:
            owner_nid = project_id.split(":", 1)[0]
        if not owner_nid:
            owner_nid = ident.node_id

        if owner_nid == ident.node_id:
            return await self.stream_local_turn(
                coord,
                session_id=sid,
                content=text,
                project_id=project_id,
                client_msg_id=cid,
                origin_node_id=orig_nid,
                force_takeover=force_takeover,
                on_frame=on_frame,
            )

        peer = await asyncio.to_thread(st.get_peer, owner_nid)
        if peer is None or await asyncio.to_thread(st.is_revoked, owner_nid) or peer.status == "revoked":
            raise PermissionError(f"unknown or revoked peer node {owner_nid!r}")
        if "send_messages" not in peer.permissions:
            raise PermissionError(f"peer {owner_nid!r} lacks send_messages permission")

        await asyncio.to_thread(
            self._check_continuity_lease,
            coord,
            sid,
            origin_node_id=orig_nid,
            force_takeover=force_takeover,
        )

        mirror_stid = self.open_stream(sid, origin_node_id=owner_nid)
        new_path = ",".join((*visited_path, ident.node_id))
        clean_proj = project_id
        if isinstance(clean_proj, str) and clean_proj.startswith(f"@{owner_nid}/"):
            clean_proj = clean_proj.split("/", 1)[1]
        fwd_body = {
            "session_id": sid,
            "content": text,
            "client_msg_id": cid,
            "project_id": clean_proj,
            "target_node_id": owner_nid,
            "origin_node_id": orig_nid,
            "force_takeover": force_takeover,
        }

        async def _forward_frame(raw_frame: dict[str, Any]) -> None:
            ftype = str(raw_frame.get("frame_type") or "delta")
            fpayload = dict(raw_frame.get("payload") or {})
            if ftype in {"done", "error"}:
                published = self.close_stream(
                    mirror_stid,
                    final_text=str(fpayload.get("reply_text") or ""),
                    error=str(fpayload["error"]) if ftype == "error" else None,
                    origin_node_id=str(raw_frame.get("origin_node_id") or owner_nid),
                )
            else:
                published = self.publish(
                    mirror_stid,
                    ftype,
                    fpayload,
                    origin_node_id=str(raw_frame.get("origin_node_id") or owner_nid),
                )
            doc = published.to_dict()
            if on_frame is not None:
                res = on_frame(doc)
                if inspect.isawaitable(res):
                    await res

        collected_deltas: list[str] = []
        final_reply: str | None = None
        remote_error: str | None = None
        received_any = False

        routes = list(dict.fromkeys([r for r in [peer.active_route, *peer.routes] if r]))
        if peer.outbound_token:
            for route in routes:
                if coord._transport_resolver is None:
                    try:
                        await asyncio.to_thread(_assert_safe_mesh_route_dns, route)
                    except MeshCoordinatorError:
                        continue
                try:
                    async with coord._make_client(route, token=peer.outbound_token, timeout_s=60.0) as client:
                        async with client.stream(
                            "POST",
                            "/api/mesh/messages/stream",
                            json=fwd_body,
                            headers={
                                MESH_PATH_HEADER: new_path,
                                "Accept": "text/event-stream",
                            },
                        ) as resp:
                            if resp.status_code in (401, 403):
                                err_body = await resp.aread()
                                if resp.status_code == 401:
                                    await asyncio.to_thread(st.set_peer_status, owner_nid, "revoked")
                                raise PermissionError(
                                    f"remote peer {owner_nid!r} denied streaming turn: {err_body.decode('utf-8', 'replace')}"
                                )
                            if resp.status_code != 200:
                                continue
                            await asyncio.to_thread(st.set_peer_status, owner_nid, "online", active_route=route)
                            async for line in resp.aiter_lines():
                                s = line.strip()
                                if not s.startswith("data:"):
                                    continue
                                raw_json = s[5:].strip()
                                if not raw_json or raw_json == "[DONE]":
                                    continue
                                try:
                                    frame_obj = json.loads(raw_json)
                                except ValueError:
                                    continue
                                if not isinstance(frame_obj, dict):
                                    continue
                                received_any = True
                                await _forward_frame(frame_obj)
                                ft = str(frame_obj.get("frame_type") or "")
                                fp = frame_obj.get("payload") or {}
                                if ft == "delta" and isinstance(fp.get("text"), str):
                                    collected_deltas.append(fp["text"])
                                elif ft == "done":
                                    final_reply = str(fp.get("reply_text") or "")
                                elif ft == "error":
                                    remote_error = str(fp.get("error") or "remote_stream_error")
                            break
                except (httpx.HTTPError, OSError):
                    _log.debug("direct SSE turn stream failed to %s via %s", owner_nid, route, exc_info=True)
                    continue

        if not received_any:
            relay_rpc = coord.get_relay_rpc()
            if relay_rpc is not None:
                if hasattr(relay_rpc, "call_peer_stream"):
                    async def _on_rpc_frame(frame_obj: dict[str, Any]) -> None:
                        nonlocal final_reply, received_any, remote_error
                        if not isinstance(frame_obj, dict):
                            return
                        received_any = True
                        await _forward_frame(frame_obj)
                        ft = str(frame_obj.get("frame_type") or "")
                        fp = frame_obj.get("payload") or {}
                        if ft == "delta" and isinstance(fp.get("text"), str):
                            collected_deltas.append(fp["text"])
                        elif ft == "done":
                            final_reply = str(fp.get("reply_text") or "")
                        elif ft == "error":
                            remote_error = str(fp.get("error") or "remote_stream_error")

                    status, payload = await relay_rpc.call_peer_stream(
                        owner_nid,
                        "POST",
                        "/api/mesh/messages/stream",
                        fwd_body,
                        on_frame=_on_rpc_frame,
                        idle_timeout_s=60.0,
                    )
                    if status in (401, 403):
                        raise PermissionError(str((payload or {}).get("error") or "peer_denied"))
                    if status == 200 and isinstance(payload, dict):
                        if not received_any:
                            received_any = True
                            for frame_obj in payload.get("frames") or ():
                                if isinstance(frame_obj, dict):
                                    await _on_rpc_frame(frame_obj)
                        if final_reply is None and remote_error is None and isinstance(payload.get("reply_text"), str):
                            final_reply = payload["reply_text"]
                else:
                    status, payload = await relay_rpc.call_peer(
                        owner_nid,
                        "POST",
                        "/api/mesh/messages/stream",
                        {**fwd_body, "mode": "json"},
                        timeout_s=60.0,
                    )
                    if status in (401, 403):
                        raise PermissionError(str((payload or {}).get("error") or "peer_denied"))
                    if status == 200 and isinstance(payload, dict):
                        received_any = True
                        for frame_obj in payload.get("frames") or ():
                            if isinstance(frame_obj, dict):
                                await _forward_frame(frame_obj)
                                ft = str(frame_obj.get("frame_type") or "")
                                fp = frame_obj.get("payload") or {}
                                if ft == "delta" and isinstance(fp.get("text"), str):
                                    collected_deltas.append(fp["text"])
                                elif ft == "done":
                                    final_reply = str(fp.get("reply_text") or "")
                                elif ft == "error":
                                    remote_error = str(fp.get("error") or "remote_stream_error")
                        if final_reply is None and isinstance(payload.get("reply_text"), str):
                            final_reply = payload["reply_text"]

        if not received_any:
            err_msg = f"peer {owner_nid!r} unreachable for live turn streaming"
            err_frame = self.close_stream(mirror_stid, final_text="", error=err_msg, origin_node_id=owner_nid)
            if on_frame is not None:
                res = on_frame(err_frame.to_dict())
                if inspect.isawaitable(res):
                    await res
            raise MeshCoordinatorError(err_msg)

        if final_reply is None and remote_error is None:
            trunc_msg = "remote_stream_truncated"
            err_frame = self.close_stream(
                mirror_stid,
                final_text="".join(collected_deltas),
                error=trunc_msg,
                origin_node_id=owner_nid,
            )
            if on_frame is not None:
                res = on_frame(err_frame.to_dict())
                if inspect.isawaitable(res):
                    await res
            raise MeshCoordinatorError(trunc_msg)

        if remote_error is not None:
            if (
                remote_error.startswith("session_lease_held_by_peer")
                or "denied" in remote_error.lower()
                or "forbidden" in remote_error.lower()
            ):
                raise PermissionError(remote_error)
            raise MeshCoordinatorError(remote_error)

        eff_reply = final_reply if final_reply is not None else "".join(collected_deltas)
        clean_content, _ = _scrub_mesh_text(text)
        clean_reply, _ = _scrub_mesh_text(eff_reply)
        await asyncio.to_thread(
            st.record_message,
            cid,
            session_id=sid,
            owner_node_id=owner_nid,
            origin_node_id=orig_nid,
            role="user",
            content=clean_content,
            status="delivered",
            reply_text=clean_reply,
            mesh_project_id=f"{owner_nid}:{clean_proj}" if clean_proj and ":" not in str(clean_proj) else clean_proj,
        )
        ss = coord.get_session_store()
        if ss is not None:
            await asyncio.to_thread(
                hydrate_mesh_session_into_store,
                sid,
                mesh_store=st,
                session_store=ss,
            )
        frames = self.replay(mirror_stid)
        return {
            "stream_id": mirror_stid,
            "session_id": sid,
            "owner_node_id": owner_nid,
            "status": "delivered",
            "reply_text": clean_reply,
            "frames": frames,
            "frames_count": len(frames),
        }


_DEFAULT_BROKER: MeshTurnStreamBroker | None = None
_BROKER_LOCK = threading.Lock()


def get_mesh_turn_stream_broker() -> MeshTurnStreamBroker:
    global _DEFAULT_BROKER
    with _BROKER_LOCK:
        if _DEFAULT_BROKER is None:
            _DEFAULT_BROKER = MeshTurnStreamBroker()
        return _DEFAULT_BROKER


def reset_mesh_turn_stream_broker() -> None:
    global _DEFAULT_BROKER
    with _BROKER_LOCK:
        _DEFAULT_BROKER = None


__all__ = [
    "LocalStreamEmitter",
    "LocalStreamHandler",
    "MeshTurnStreamBroker",
    "StreamFrame",
    "StreamFrameHook",
    "get_mesh_turn_stream_broker",
    "reset_mesh_turn_stream_broker",
]
