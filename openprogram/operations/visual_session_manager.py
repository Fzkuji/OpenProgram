"""Lifecycle, live streaming & durable human-takeover manager for sandbox & mesh visual sessions."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable
from urllib.parse import quote, urlsplit

from openprogram.host._platform.filesystem import PRIVATE_DIRECTORY_MODE, replace_file
from openprogram.host.backend.visual_runtime import (
    VisualRuntimeDriver,
    create_visual_driver,
    scrub_visual_text,
)
from openprogram.host.sandbox.network_policy import EgressPolicyEvaluator
from openprogram.operations.mesh.coordinator import (
    get_mesh_coordinator,
    register_mesh_revoke_hook,
)
from openprogram.operations.mesh.visual_proxy import (
    RemoteMeshVisualDriver,
    get_mesh_peer_visual_host,
)
from openprogram.operations.sandbox_hibernator import get_sandbox_hibernator
from openprogram.operations.sandbox_manager import get_sandbox_manager
from openprogram.runtime.execution.visual_taint import (
    detect_human_takeover_trigger,
    taint_visual_observation,
)
from openprogram.runtime.execution.waits import DurableWaitStore
from openprogram.state.audit_chain import get_audit_chain_store
from openprogram.state.backend_adapter import (
    distributed_coordination_enabled,
    get_state_backend_adapter,
)
from openprogram.state.secrets.envelope import decrypt_bytes, encrypt_bytes
from openprogram.state.paths import get_run_state_path
from openprogram.state.relational import configured_relational_dialect
from openprogram.state.sandbox.volumes import get_sandbox_volume_store
from openprogram.state.sandbox.visual_sessions import (
    VisualSessionStore,
    get_visual_session_store,
    hash_takeover_token,
)

_log = logging.getLogger(__name__)

_PROFILE_FILENAME = "profile_state.enc"
_O_BINARY = getattr(os, "O_BINARY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_MAX_STREAM_SUBSCRIBERS_PER_SESSION = 32
_LOCK = threading.Lock()
_DEFAULT_VISUAL_MGR: VisualSessionManager | None = None


def _safe_audit_url(raw_url: str, *, workspace_id: str) -> str:
    """Strip query/fragment and scrub sensitive substrings before writing URLs to visual audit logs."""
    raw = str(raw_url or "").strip()
    if not raw:
        return ""
    try:
        sp = urlsplit(raw)
        if sp.scheme and sp.netloc:
            base = f"{sp.scheme}://{sp.hostname or ''}{f':{sp.port}' if sp.port else ''}{sp.path or ''}"
            return scrub_visual_text(base, workspace_id=workspace_id)[:256]
    except ValueError:
        pass
    stripped = raw.split("?", 1)[0].split("#", 1)[0]
    return scrub_visual_text(stripped, workspace_id=workspace_id)[:256]


def _atomic_write_private_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIRECTORY_MODE)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    fd = os.open(
        tmp,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_BINARY,
        0o600,
    )
    try:
        view = memoryview(payload)
        sent = 0
        while sent < len(payload):
            sent += os.write(fd, view[sent:])
        os.fsync(fd)
    finally:
        os.close(fd)
    replace_file(tmp, path)


def _read_private_bytes(path: Path) -> bytes:
    fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW | _O_BINARY)
    try:
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


class VisualSessionManager:
    """Manages browser/desktop visual drivers across sandboxes & paired mesh nodes."""

    def __init__(
        self,
        *,
        store: VisualSessionStore | None = None,
        wait_store: DurableWaitStore | None = None,
        backend_adapter: Any | None = None,
        worker_id: str | None = None,
        mesh_coordinator: Any | None = None,
        mesh_transport_factory: Callable[[str], Any] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._wait_store = wait_store
        self._adapter = backend_adapter
        self.worker_id = str(worker_id or f"vworker_{os.getpid()}_{secrets.token_hex(3)}")
        self._mesh_coord = mesh_coordinator
        self._mesh_transport_factory = mesh_transport_factory
        self._clock = clock
        self._lock = threading.RLock()
        self._drivers: dict[str, VisualRuntimeDriver] = {}
        self._subscribers: dict[str, dict[str, tuple[asyncio.AbstractEventLoop | None, asyncio.Queue[dict[str, Any]]]]] = {}
        register_mesh_revoke_hook("visual_sessions", self._on_mesh_node_revoked)

    def _st(self) -> VisualSessionStore:
        if self._store is None:
            self._store = get_visual_session_store()
        return self._store

    def _ws(self) -> DurableWaitStore | None:
        return self._wait_store

    def _resolve_wait_store(self, wait_store: DurableWaitStore | None = None) -> DurableWaitStore | None:
        if wait_store is not None:
            return wait_store
        if self._wait_store is not None:
            return self._wait_store
        if get_run_state_path().exists() or configured_relational_dialect() == "postgres":
            from openprogram.runtime.execution import default_store as _default_exec_store

            return DurableWaitStore(_default_exec_store())
        return None

    def _pub(self) -> Any | None:
        if self._adapter is not None:
            return self._adapter
        if distributed_coordination_enabled():
            return get_state_backend_adapter()
        return None

    def _on_mesh_node_revoked(self, node_id: str) -> None:
        self.revoke_peer(node_id)

    @staticmethod
    def _profile_aad(workspace_id: str, volume_id: str) -> bytes:
        return f"visual-profile:{workspace_id}:{volume_id}".encode("utf-8")

    def _load_profile_into_driver(
        self,
        *,
        driver: VisualRuntimeDriver,
        workspace_id: str,
        volume_id: str,
    ) -> bool:
        vols = get_sandbox_volume_store()
        vol = vols.get_volume(volume_id)
        if vol is None or vol.workspace_id != workspace_id:
            raise FileNotFoundError(f"profile volume {volume_id!r} not found")
        vdir = vols.volume_dir(volume_id)
        pfile = vdir / _PROFILE_FILENAME
        if not pfile.exists():
            return False
        raw = _read_private_bytes(pfile)
        envelope = json.loads(raw.decode("utf-8"))
        plaintext = decrypt_bytes(envelope, aad=self._profile_aad(workspace_id, volume_id))
        state = json.loads(plaintext.decode("utf-8"))
        driver.import_profile_state(state)
        return True

    def _save_profile_from_driver(
        self,
        *,
        driver: VisualRuntimeDriver,
        workspace_id: str,
        volume_id: str,
    ) -> bool:
        if isinstance(driver, RemoteMeshVisualDriver):
            return False
        vols = get_sandbox_volume_store()
        vol = vols.get_volume(volume_id)
        if vol is None or vol.workspace_id != workspace_id:
            return False
        vdir = vols.volume_dir(volume_id)
        state = driver.export_profile_state()
        plaintext = json.dumps(state, separators=(",", ":"), sort_keys=True).encode("utf-8")
        envelope = encrypt_bytes(plaintext, aad=self._profile_aad(workspace_id, volume_id))
        payload = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
        _atomic_write_private_bytes(vdir / _PROFILE_FILENAME, payload)
        return True

    def _audit_chain(
        self,
        *,
        action: str,
        workspace_id: str,
        actor_principal: str,
        visual_id: str,
        outcome: str = "success",
        metadata: dict[str, Any] | None = None,
    ) -> None:
        with contextlib.suppress(Exception):
            get_audit_chain_store().append(
                category="visual",
                action=action,
                outcome=outcome,
                actor_principal=actor_principal,
                workspace_id=workspace_id,
                resource=visual_id,
                metadata=dict(metadata or {}),
            )

    def _broadcast_event(self, visual_id: str, event: dict[str, Any]) -> None:
        if event.get("type") == "frame":
            if event.get("status") == "closed":
                return
            latest = self._st().get_session(visual_id)
            if latest is not None and latest.get("status") == "closed":
                return
        payload = {"worker_id": self.worker_id, **dict(event)}
        pub = self._pub()
        if pub is not None:
            try:
                seq = int(
                    pub.publish(
                        f"visual:{visual_id}",
                        json.dumps(payload, separators=(",", ":"), sort_keys=True),
                    )
                )
                payload["seq"] = seq
            except Exception as exc:
                _log.debug("visual pubsub publish failed for %s: %s", visual_id, exc)
        with self._lock:
            subs = list(self._subscribers.get(visual_id, {}).values())
        for loop, q in subs:
            try:
                if loop is not None and not loop.is_closed():
                    def _push(target_q=q, item=payload) -> None:
                        if target_q.full():
                            with contextlib.suppress(asyncio.QueueEmpty):
                                target_q.get_nowait()
                        with contextlib.suppress(asyncio.QueueFull):
                            target_q.put_nowait(item)

                    loop.call_soon_threadsafe(_push)
                else:
                    if q.full():
                        with contextlib.suppress(asyncio.QueueEmpty):
                            q.get_nowait()
                    with contextlib.suppress(asyncio.QueueFull):
                        q.put_nowait(payload)
            except Exception:
                _log.debug("visual stream broadcast drop", exc_info=True)

    def current_stream_seq(self, visual_id: str) -> int:
        pub = self._pub()
        if pub is None:
            return 0
        try:
            return int(pub.head_seq(f"visual:{visual_id}"))
        except Exception:
            return 0

    def replay_stream_events(self, visual_id: str, *, after_seq: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        pub = self._pub()
        if pub is None:
            return []
        try:
            rows = pub.replay_since(f"visual:{visual_id}", int(after_seq), limit=limit)
        except Exception:
            return []
        out: list[dict[str, Any]] = []
        for seq, raw in rows:
            try:
                doc = json.loads(raw)
                if isinstance(doc, dict):
                    doc.setdefault("seq", int(seq))
                    out.append(doc)
            except ValueError:
                continue
        return out

    def poll_remote_stream_events(
        self,
        visual_id: str,
        *,
        after_seq: int = 0,
        limit: int = 200,
    ) -> tuple[int, list[dict[str, Any]]]:
        """Fetch HA pubsub events published by remote workers after *after_seq*."""
        events = self.replay_stream_events(visual_id, after_seq=after_seq, limit=limit)
        max_seq = int(after_seq)
        remote: list[dict[str, Any]] = []
        for ev in events:
            seq = int(ev.get("seq") or 0)
            if seq > max_seq:
                max_seq = seq
            if str(ev.get("worker_id") or "") == self.worker_id:
                continue
            remote.append(ev)
        return max_seq, remote

    def subscribe_stream(self, visual_id: str) -> tuple[str, asyncio.Queue[dict[str, Any]]]:
        sub_id = secrets.token_hex(8)
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        with self._lock:
            bucket = self._subscribers.setdefault(visual_id, {})
            if len(bucket) >= _MAX_STREAM_SUBSCRIBERS_PER_SESSION:
                oldest = next(iter(bucket))
                bucket.pop(oldest, None)
            bucket[sub_id] = (loop, q)
        return sub_id, q

    def unsubscribe_stream(self, visual_id: str, sub_id: str) -> None:
        with self._lock:
            bucket = self._subscribers.get(visual_id)
            if bucket is not None:
                bucket.pop(sub_id, None)
                if not bucket:
                    self._subscribers.pop(visual_id, None)

    def _verify_mesh_peer_visual(self, node_id: str) -> None:
        coord = self._mesh_coord or get_mesh_coordinator()
        mstore = coord.store()
        if mstore.is_revoked(node_id):
            raise PermissionError(f"peer {node_id!r} is revoked")
        peer = mstore.get_peer(node_id)
        if peer is None or peer.status == "revoked":
            raise PermissionError(f"peer {node_id!r} is not trusted or revoked")
        if "visual_control" not in peer.permissions:
            raise PermissionError(f"peer_lacks_visual_control: {node_id!r}")

    def _build_driver_for_session(
        self,
        *,
        host_kind: str,
        node_id: str | None,
        mode: str,
        viewport_width: int,
        viewport_height: int,
        initial_url: str,
        backend_mode: str = "auto",
        egress_evaluator: EgressPolicyEvaluator | None = None,
    ) -> VisualRuntimeDriver:
        if host_kind == "mesh_node" and node_id and backend_mode != "virtual":
            coord = self._mesh_coord or get_mesh_coordinator()
            mstore = coord.store()
            ident = mstore.get_identity()
            if node_id != ident.node_id:
                peer = mstore.get_peer(node_id)
                relay_rpc = coord.get_relay_rpc()
                custom_transport = self._mesh_transport_factory(node_id) if self._mesh_transport_factory else None
                has_remote_transport = bool(
                    custom_transport is not None
                    or relay_rpc is not None
                    or (peer is not None and peer.outbound_token)
                )
                if has_remote_transport:
                    return RemoteMeshVisualDriver(
                        node_id=node_id,
                        mode=mode,
                        viewport_width=viewport_width,
                        viewport_height=viewport_height,
                        initial_url=initial_url,
                        store=mstore,
                        transport=custom_transport,
                        rpc_fallback=relay_rpc.as_sync_hook() if relay_rpc is not None else None,
                    )
                if backend_mode == "remote":
                    raise ConnectionError(f"peer {node_id!r} has no reachable visual transport")
        return create_visual_driver(
            mode,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            initial_url=initial_url,
            backend_mode=backend_mode,
            egress_evaluator=egress_evaluator,
        )

    def _ensure_host_ready(self, session: dict[str, Any]) -> None:
        host_kind = session.get("host_kind")
        if host_kind == "mesh_node":
            nid = str(session.get("node_id") or "")
            self._verify_mesh_peer_visual(nid)
            return
        sbx_id = session.get("sandbox_id")
        if host_kind == "sandbox" and isinstance(sbx_id, str) and sbx_id.strip():
            ws = str(session.get("workspace_id") or "default")
            get_sandbox_hibernator().ensure_awake(sbx_id, workspace_id=ws)

    def _get_or_init_driver(
        self,
        session: dict[str, Any],
        *,
        backend_mode: str = "auto",
        egress_evaluator: EgressPolicyEvaluator | None = None,
    ) -> VisualRuntimeDriver:
        vid = str(session["visual_id"])
        with self._lock:
            existing = self._drivers.get(vid)
            if existing is not None:
                return existing
        drv = self._build_driver_for_session(
            host_kind=str(session.get("host_kind") or "sandbox"),
            node_id=session.get("node_id"),
            mode=str(session.get("mode") or "cdp_browser"),
            viewport_width=int(session.get("viewport_width") or 1280),
            viewport_height=int(session.get("viewport_height") or 800),
            initial_url=str(session.get("current_url") or "about:blank"),
            backend_mode=backend_mode,
            egress_evaluator=egress_evaluator,
        )
        try:
            drv.start()
            vol_id = session.get("profile_volume_id")
            if isinstance(vol_id, str) and vol_id.strip():
                with contextlib.suppress(FileNotFoundError):
                    self._load_profile_into_driver(
                        driver=drv,
                        workspace_id=str(session.get("workspace_id") or "default"),
                        volume_id=vol_id,
                    )
        except Exception:
            with contextlib.suppress(Exception):
                drv.stop()
            raise
        winner: VisualRuntimeDriver = drv
        stale: VisualRuntimeDriver | None = None
        with self._lock:
            existing = self._drivers.get(vid)
            if existing is not None:
                winner = existing
                stale = drv
            else:
                self._drivers[vid] = drv
        if stale is not None:
            with contextlib.suppress(Exception):
                stale.stop()
        return winner

    def get_driver(self, visual_id: str) -> VisualRuntimeDriver | None:
        with self._lock:
            return self._drivers.get(visual_id)

    def open_session(
        self,
        *,
        workspace_id: str = "default",
        org_id: str | None = None,
        host_kind: str = "sandbox",
        sandbox_id: str | None = None,
        node_id: str | None = None,
        mode: str = "cdp_browser",
        profile_volume_id: str | None = None,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        initial_url: str | None = None,
        session_id: str | None = None,
        execution_id: str | None = None,
        actor_principal: str = "owner",
        backend_mode: str = "auto",
        egress_evaluator: EgressPolicyEvaluator | None = None,
    ) -> dict[str, Any]:
        ws = str(workspace_id or "default").strip() or "default"
        if host_kind == "sandbox":
            sbx = get_sandbox_manager().get_sandbox(str(sandbox_id or ""), workspace_id=ws)
            if sbx is None or sbx.get("status") == "deleted":
                raise FileNotFoundError(f"sandbox {sandbox_id!r} not found")
            get_sandbox_hibernator().ensure_awake(str(sandbox_id), workspace_id=ws)
        elif host_kind == "mesh_node":
            self._verify_mesh_peer_visual(str(node_id or ""))
        else:
            raise ValueError(f"unsupported host_kind: {host_kind!r}")

        if profile_volume_id:
            vol = get_sandbox_volume_store().get_volume(profile_volume_id)
            if vol is None or vol.workspace_id != ws:
                raise FileNotFoundError(f"profile volume {profile_volume_id!r} not found")

        st = self._st()
        driver = self._build_driver_for_session(
            host_kind=host_kind,
            node_id=node_id,
            mode=mode,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            initial_url=initial_url or "about:blank",
            backend_mode=backend_mode,
            egress_evaluator=egress_evaluator,
        )
        try:
            driver.start()
            if profile_volume_id:
                self._load_profile_into_driver(
                    driver=driver,
                    workspace_id=ws,
                    volume_id=profile_volume_id,
                )
            frame = driver.capture_frame(only_if_changed=False)
            assert frame is not None

            rec = st.create_session(
                workspace_id=ws,
                org_id=org_id,
                host_kind=host_kind,
                sandbox_id=sandbox_id,
                node_id=node_id,
                session_id=session_id,
                execution_id=execution_id,
                mode=mode,
                profile_volume_id=profile_volume_id,
                viewport_width=viewport_width,
                viewport_height=viewport_height,
                current_url=frame.url,
                status="agent_active",
                now=self._clock(),
            )
        except Exception:
            with contextlib.suppress(Exception):
                driver.stop()
            raise
        rec = st.update_session(
            rec["visual_id"],
            workspace_id=ws,
            frame_seq=frame.seq,
            last_frame_digest=frame.digest,
            now=self._clock(),
        ) or rec
        with self._lock:
            self._drivers[rec["visual_id"]] = driver

        st.append_audit(
            visual_id=rec["visual_id"],
            workspace_id=ws,
            actor="system",
            actor_principal=actor_principal,
            action="session.open",
            target_summary=f"{host_kind}:{sandbox_id or node_id} url={_safe_audit_url(frame.url, workspace_id=ws)}",
            frame_digest=frame.digest,
            outcome="ok",
            now=self._clock(),
        )
        self._audit_chain(
            action="session.open",
            workspace_id=ws,
            actor_principal=actor_principal,
            visual_id=rec["visual_id"],
            metadata={"host_kind": host_kind, "mode": mode},
        )
        return {"session": rec, "frame": frame.to_dict()}

    def execute_action(
        self,
        visual_id: str,
        *,
        action: str,
        args: dict[str, Any] | None = None,
        actor: str = "agent",
        actor_principal: str = "agent",
        workspace_id: str | None = None,
        session_id: str | None = None,
        org_id: str | None = None,
    ) -> dict[str, Any]:
        st = self._st()
        sess = st.get_session(visual_id, workspace_id=workspace_id, now=self._clock())
        if sess is None:
            raise FileNotFoundError(f"visual session {visual_id!r} not found")
        if sess["status"] == "closed":
            raise ValueError("visual session is closed")
        if actor == "agent" and sess["status"] in {"awaiting_human", "human_takeover"}:
            raise PermissionError("human_takeover_active: agent actions paused until human handback")

        self._ensure_host_ready(sess)
        driver = self._get_or_init_driver(sess)
        ws = str(sess["workspace_id"] or "default")
        result = driver.execute_action(action, args, workspace_id=ws)
        snap = driver.capture_snapshot(workspace_id=ws, reuse_last_frame=True)
        frame = snap.frame

        eff_sid = session_id or sess.get("session_id")
        eff_org = org_id if org_id is not None else sess.get("org_id")
        taint_info = taint_visual_observation(
            session_id=eff_sid,
            visual_id=visual_id,
            url=snap.url,
            dom_text=snap.dom_text,
            a11y_tree=snap.a11y_tree,
            workspace_id=ws,
            org_id=eff_org,
        )
        trigger = detect_human_takeover_trigger(
            url=snap.url,
            title=snap.title,
            dom_text=snap.dom_text,
            a11y_tree=snap.a11y_tree,
        )
        closed_mid_flight = False
        try:
            updated = st.update_session(
                visual_id,
                workspace_id=ws,
                current_url=snap.url,
                frame_seq=frame.seq,
                last_frame_digest=frame.digest,
                now=self._clock(),
            ) or sess
        except ValueError:
            latest = st.get_session(visual_id, workspace_id=ws, now=self._clock())
            if latest is None or latest.get("status") != "closed":
                raise
            updated = latest
            closed_mid_flight = True
            with self._lock:
                stale_drv = self._drivers.pop(visual_id, None)
            if stale_drv is not None:
                with contextlib.suppress(Exception):
                    stale_drv.stop()

        raw_target = (args or {}).get("url") or (args or {}).get("ref") or (args or {}).get("text") or ""
        scrubbed_target = scrub_visual_text(str(raw_target), workspace_id=ws)[:240]
        st.append_audit(
            visual_id=visual_id,
            workspace_id=ws,
            actor=actor,
            actor_principal=actor_principal,
            action=action,
            target_summary=scrubbed_target,
            frame_digest=frame.digest,
            dom_hash=snap.dom_hash,
            taint_tier=str(taint_info.get("taint_tier") or "untrusted_external"),
            outcome="ok",
            now=self._clock(),
        )
        if not closed_mid_flight and updated.get("status") != "closed":
            self._broadcast_event(
                visual_id,
                {
                    "type": "frame",
                    "visual_id": visual_id,
                    "status": updated["status"],
                    "frame": frame.to_dict(),
                    "takeover_trigger": trigger.to_dict() if trigger.triggered else None,
                },
            )
        return {
            "session": updated,
            "result": result,
            "frame": frame.to_dict(),
            "taint": taint_info,
            "takeover_trigger": trigger.to_dict(),
        }

    def capture_snapshot(
        self,
        visual_id: str,
        *,
        workspace_id: str | None = None,
        session_id: str | None = None,
        org_id: str | None = None,
        actor: str = "agent",
        actor_principal: str = "agent",
    ) -> dict[str, Any]:
        st = self._st()
        sess = st.get_session(visual_id, workspace_id=workspace_id, now=self._clock())
        if sess is None:
            raise FileNotFoundError(f"visual session {visual_id!r} not found")
        if sess["status"] == "closed":
            raise ValueError("visual session is closed")
        self._ensure_host_ready(sess)
        driver = self._get_or_init_driver(sess)
        ws = str(sess["workspace_id"] or "default")
        snap = driver.capture_snapshot(workspace_id=ws)

        eff_sid = session_id or sess.get("session_id")
        eff_org = org_id if org_id is not None else sess.get("org_id")
        taint_info = taint_visual_observation(
            session_id=eff_sid,
            visual_id=visual_id,
            url=snap.url,
            dom_text=snap.dom_text,
            a11y_tree=snap.a11y_tree,
            workspace_id=ws,
            org_id=eff_org,
        )
        trigger = detect_human_takeover_trigger(
            url=snap.url,
            title=snap.title,
            dom_text=snap.dom_text,
            a11y_tree=snap.a11y_tree,
        )
        try:
            updated = st.update_session(
                visual_id,
                workspace_id=ws,
                current_url=snap.url,
                frame_seq=snap.frame.seq,
                last_frame_digest=snap.frame.digest,
                now=self._clock(),
            ) or sess
        except ValueError:
            latest = st.get_session(visual_id, workspace_id=ws, now=self._clock())
            if latest is None or latest.get("status") != "closed":
                raise
            updated = latest
            with self._lock:
                stale_drv = self._drivers.pop(visual_id, None)
            if stale_drv is not None:
                with contextlib.suppress(Exception):
                    stale_drv.stop()
        st.append_audit(
            visual_id=visual_id,
            workspace_id=ws,
            actor=actor,
            actor_principal=actor_principal,
            action="snapshot",
            target_summary=f"url={_safe_audit_url(snap.url, workspace_id=ws)}",
            frame_digest=snap.frame.digest,
            dom_hash=snap.dom_hash,
            taint_tier=str(taint_info.get("taint_tier") or "untrusted_external"),
            outcome="ok",
            now=self._clock(),
        )
        return {
            "session": updated,
            "snapshot": snap.to_dict(),
            "taint": taint_info,
            "takeover_trigger": trigger.to_dict(),
        }

    def request_human_takeover(
        self,
        visual_id: str,
        *,
        reason: str = "Human verification required",
        ttl_s: float = 900.0,
        workspace_id: str | None = None,
        base_url: str = "",
        wait_store: DurableWaitStore | None = None,
        execution_id: str | None = None,
        attempt_id: str | None = None,
        generation: int | None = None,
        notify_fn: Callable[[dict[str, Any]], Any] | None = None,
        actor_principal: str = "agent",
    ) -> dict[str, Any]:
        st = self._st()
        sess = st.get_session(visual_id, workspace_id=workspace_id, now=self._clock())
        if sess is None:
            raise FileNotFoundError(f"visual session {visual_id!r} not found")
        if sess["status"] == "closed":
            raise ValueError("visual session is closed")
        ws = str(sess["workspace_id"] or "default")
        now = float(self._clock())
        if isinstance(ttl_s, bool) or not math.isfinite(float(ttl_s)):
            raise ValueError("ttl_s must be finite")
        bounded_ttl = max(30.0, min(float(ttl_s), 3600.0))
        expires_at = now + bounded_ttl

        raw_token = f"opvt_{secrets.token_urlsafe(32)}"
        tok_hash = hash_takeover_token(raw_token)
        clean_reason = scrub_visual_text(str(reason or "Human takeover requested"), workspace_id=ws)[:512]
        prefix = str(base_url or "").rstrip("/")
        redacted_url = (
            f"{prefix}/api/visual-sessions/{quote(visual_id, safe='')}/stream"
            if prefix
            else f"/api/visual-sessions/{quote(visual_id, safe='')}/stream"
        )
        takeover_url = redacted_url

        wait_id: str | None = None
        wstore = self._resolve_wait_store(wait_store)
        eff_exec_id = execution_id or sess.get("execution_id")
        eff_att_id = attempt_id
        eff_gen = generation
        if wstore is not None and eff_exec_id and (eff_att_id is None or eff_gen is None):
            from openprogram.runtime.execution.attempts import AttemptStore

            exec_rec = wstore.executions.get_execution(str(eff_exec_id))
            att_store = AttemptStore(wstore.executions)
            att = (
                att_store.get(exec_rec.current_attempt_id)
                if exec_rec is not None and exec_rec.current_attempt_id
                else None
            )
            if att is None:
                attempts = att_store.list_for_execution(str(eff_exec_id))
                att = next(
                    (a for a in reversed(attempts) if a.status.value in {"active", "leased"}),
                    attempts[-1] if attempts else None,
                )
            if att is not None:
                if eff_att_id is None:
                    eff_att_id = att.attempt_id
                if eff_gen is None:
                    eff_gen = att.generation
        if wstore is not None and eff_exec_id and eff_att_id is not None and eff_gen is not None:
            wait_rec = wstore.open_wait(
                execution_id=str(eff_exec_id),
                attempt_id=str(eff_att_id),
                generation=int(eff_gen),
                kind="human_takeover",
                request={
                    "prompt": clean_reason,
                    "visual_id": visual_id,
                    "workspace_id": ws,
                    "takeover_url": redacted_url,
                    "takeover_reason": clean_reason,
                    "asked_in_session": sess.get("session_id"),
                },
                policy_snapshot={
                    "version": 1,
                    "kind": "human_takeover",
                    "on_answer": "continue",
                    "on_decline": "fail",
                    "on_timeout": "fail",
                },
                expires_at=expires_at,
            )
            wait_id = wait_rec.wait_id

        updated = st.set_takeover_state(
            visual_id,
            status="awaiting_human",
            reason=clean_reason,
            token_hash=tok_hash,
            expires_at=expires_at,
            wait_id=wait_id,
            workspace_id=ws,
            now=now,
        )
        assert updated is not None
        st.append_audit(
            visual_id=visual_id,
            workspace_id=ws,
            actor="agent",
            actor_principal=actor_principal,
            action="takeover.request",
            target_summary=clean_reason,
            outcome="awaiting_human",
            now=now,
        )
        self._audit_chain(
            action="takeover.request",
            workspace_id=ws,
            actor_principal=actor_principal,
            visual_id=visual_id,
            metadata={"reason": clean_reason, "wait_id": wait_id},
        )
        self._broadcast_event(
            visual_id,
            {
                "type": "takeover.requested",
                "visual_id": visual_id,
                "status": "awaiting_human",
                "reason": clean_reason,
                "wait_id": wait_id,
                "expires_at": expires_at,
            },
        )
        payload = {
            "session": updated,
            "takeover_token": raw_token,
            "takeover_url": takeover_url,
            "wait_id": wait_id,
            "expires_at": expires_at,
        }
        if notify_fn is not None:
            with contextlib.suppress(Exception):
                notify_fn(payload)
        return payload

    def _authorize_takeover(
        self,
        visual_id: str,
        *,
        takeover_token: str | None = None,
        workspace_id: str | None = None,
        owner_authenticated: bool = False,
    ) -> dict[str, Any]:
        st = self._st()
        if isinstance(takeover_token, str) and takeover_token.strip():
            sess = st.verify_takeover_token(visual_id, takeover_token, now=self._clock())
            if sess is None:
                raise PermissionError("invalid_or_expired_takeover_token")
            return sess
        if owner_authenticated:
            sess = st.get_session(visual_id, workspace_id=workspace_id, now=self._clock())
            if sess is None:
                raise FileNotFoundError(f"visual session {visual_id!r} not found")
            if sess["status"] == "closed":
                raise ValueError("visual session is closed")
            return sess
        raise PermissionError("takeover_authentication_required")

    def claim_human_takeover(
        self,
        visual_id: str,
        *,
        takeover_token: str | None = None,
        actor_principal: str = "human",
        workspace_id: str | None = None,
        owner_authenticated: bool = False,
    ) -> dict[str, Any]:
        sess = self._authorize_takeover(
            visual_id,
            takeover_token=takeover_token,
            workspace_id=workspace_id,
            owner_authenticated=owner_authenticated,
        )
        ws = str(sess["workspace_id"] or "default")
        now = float(self._clock())
        updated = self._st().set_takeover_state(
            visual_id,
            status="human_takeover",
            actor=actor_principal,
            workspace_id=ws,
            now=now,
        )
        assert updated is not None
        self._st().append_audit(
            visual_id=visual_id,
            workspace_id=ws,
            actor="human",
            actor_principal=actor_principal,
            action="takeover.claim",
            target_summary=str(sess.get("takeover_reason") or ""),
            outcome="human_takeover",
            now=now,
        )
        self._broadcast_event(
            visual_id,
            {
                "type": "takeover.claimed",
                "visual_id": visual_id,
                "status": "human_takeover",
                "actor": actor_principal,
            },
        )
        return {"session": updated}

    def complete_human_takeover(
        self,
        visual_id: str,
        *,
        takeover_token: str | None = None,
        actor_principal: str = "human",
        workspace_id: str | None = None,
        owner_authenticated: bool = False,
        note: str = "",
        save_profile: bool = True,
        wait_store: DurableWaitStore | None = None,
        cancel: bool = False,
    ) -> dict[str, Any]:
        now = float(self._clock())
        updated, wait_id = self._st().consume_takeover_token(
            visual_id,
            takeover_token=takeover_token,
            owner_authenticated=owner_authenticated,
            workspace_id=workspace_id,
            new_status="agent_active",
            clear_wait_id=True,
            now=now,
        )
        ws = str(updated["workspace_id"] or "default")
        saved_profile = False
        vol_id = updated.get("profile_volume_id")
        if save_profile and isinstance(vol_id, str) and vol_id.strip():
            driver = self.get_driver(visual_id)
            if driver is not None:
                saved_profile = bool(
                    self._save_profile_from_driver(driver=driver, workspace_id=ws, volume_id=vol_id)
                )

        wait_resolved = False
        wstore = self._resolve_wait_store(wait_store)
        if isinstance(wait_id, str) and wait_id and wstore is not None:
            wait_rec = wstore.get_wait(wait_id)
            if wait_rec is not None and wait_rec.status.value in {"open", "claimed"}:
                from openprogram.runtime.execution.model import CommandKind
                from openprogram.runtime.execution.store import ExecutionConflict

                answer_payload: Any = (
                    str(note or "Human declined takeover")
                    if cancel
                    else {
                        "action": "handback",
                        "note": str(note or ""),
                        "actor": str(actor_principal or "human"),
                        "profile_saved": saved_profile,
                    }
                )
                for attempt_idx in range(3):
                    exec_rec = wstore.executions.get_execution(wait_rec.execution_id)
                    expected_version = int(exec_rec.status_version) if exec_rec is not None else 0
                    try:
                        wstore.resolve_with_command(
                            command_id=f"cmd_ht_{wait_id}_{attempt_idx}",
                            execution_id=wait_rec.execution_id,
                            expected_version=expected_version,
                            actor={"kind": "human", "principal_id": actor_principal},
                            kind=CommandKind.WAIT_DECLINE if cancel else CommandKind.WAIT_ANSWER,
                            wait_id=wait_id,
                            generation=wait_rec.claim_generation,
                            answer=answer_payload,
                        )
                        wait_resolved = True
                        break
                    except ExecutionConflict:
                        wait_rec = wstore.get_wait(wait_id)
                        if wait_rec is None or wait_rec.status.value not in {"open", "claimed"}:
                            wait_resolved = wait_rec is not None and wait_rec.status.value == "resolved"
                            break

        clean_note = scrub_visual_text(note, workspace_id=ws)[:256]
        self._st().append_audit(
            visual_id=visual_id,
            workspace_id=ws,
            actor="human",
            actor_principal=actor_principal,
            action="takeover.cancel" if cancel else "takeover.handback",
            target_summary=clean_note,
            outcome="agent_active",
            details={"saved_profile": saved_profile, "wait_resolved": wait_resolved},
            now=now,
        )
        self._audit_chain(
            action="takeover.cancel" if cancel else "takeover.handback",
            workspace_id=ws,
            actor_principal=actor_principal,
            visual_id=visual_id,
            metadata={"saved_profile": saved_profile, "wait_resolved": wait_resolved},
        )
        self._broadcast_event(
            visual_id,
            {
                "type": "takeover.completed",
                "visual_id": visual_id,
                "status": "agent_active",
                "saved_profile": saved_profile,
                "wait_resolved": wait_resolved,
            },
        )
        return {
            "session": updated,
            "saved_profile": saved_profile,
            "wait_resolved": wait_resolved,
        }

    def execute_cdp(
        self,
        visual_id: str,
        *,
        method: str,
        params: dict[str, Any] | None = None,
        workspace_id: str | None = None,
        actor_principal: str = "owner",
    ) -> dict[str, Any]:
        sess = self._st().get_session(visual_id, workspace_id=workspace_id)
        if sess is None:
            raise FileNotFoundError(f"visual session {visual_id!r} not found")
        if sess["status"] == "closed":
            raise ValueError("visual session is closed")
        self._ensure_host_ready(sess)
        driver = self._get_or_init_driver(sess)
        ws = str(sess["workspace_id"] or "default")
        res = driver.execute_cdp(method, params, workspace_id=ws)
        self._st().append_audit(
            visual_id=visual_id,
            workspace_id=ws,
            actor="human",
            actor_principal=actor_principal,
            action=f"cdp:{method}",
            target_summary=str(method)[:128],
            outcome="ok",
            now=self._clock(),
        )
        return res

    def close_session(
        self,
        visual_id: str,
        *,
        workspace_id: str | None = None,
        save_profile: bool = True,
        actor_principal: str = "owner",
        reason: str = "closed",
    ) -> dict[str, Any] | None:
        st = self._st()
        sess = st.get_session(visual_id, workspace_id=workspace_id)
        if sess is None:
            return None
        ws = str(sess["workspace_id"] or "default")
        with self._lock:
            driver = self._drivers.pop(visual_id, None)
        if driver is not None:
            vol_id = sess.get("profile_volume_id")
            if save_profile and isinstance(vol_id, str) and vol_id.strip():
                with contextlib.suppress(Exception):
                    self._save_profile_from_driver(driver=driver, workspace_id=ws, volume_id=vol_id)
            with contextlib.suppress(Exception):
                driver.stop()
        closed = st.close_session(visual_id, workspace_id=ws, reason=reason, now=self._clock())
        st.append_audit(
            visual_id=visual_id,
            workspace_id=ws,
            actor="system",
            actor_principal=actor_principal,
            action="session.close",
            target_summary=reason,
            outcome="closed",
            now=self._clock(),
        )
        self._broadcast_event(
            visual_id,
            {"type": "session.closed", "visual_id": visual_id, "reason": reason},
        )
        return closed

    def revoke_peer(self, node_id: str) -> dict[str, int]:
        nid = str(node_id or "").strip()
        if not nid:
            return {"closed": 0}
        hosted_closed = get_mesh_peer_visual_host().revoke_peer(nid)
        st = self._st()
        target_vids: set[str] = set()
        for status_filter in ("agent_active", "awaiting_human", "human_takeover"):
            for sess in st.list_sessions(host_kind="mesh_node", node_id=nid, status=status_filter, limit=500):
                target_vids.add(str(sess["visual_id"]))
        with self._lock:
            for vid, drv in list(self._drivers.items()):
                sess = st.get_session(vid)
                if sess is not None and sess.get("host_kind") == "mesh_node" and str(sess.get("node_id") or "") == nid:
                    target_vids.add(vid)
            popped = [(vid, self._drivers.pop(vid, None)) for vid in target_vids]
        for vid, drv in popped:
            if drv is not None:
                with contextlib.suppress(Exception):
                    drv.stop()
            self._broadcast_event(
                vid,
                {"type": "session.closed", "visual_id": vid, "reason": "peer_revoked"},
            )
        count = st.revoke_sessions_for_node(nid, now=self._clock())
        return {"closed": int(count) + int(hosted_closed)}


def get_visual_session_manager() -> VisualSessionManager:
    global _DEFAULT_VISUAL_MGR
    with _LOCK:
        if _DEFAULT_VISUAL_MGR is None:
            _DEFAULT_VISUAL_MGR = VisualSessionManager()
        return _DEFAULT_VISUAL_MGR


def reset_visual_session_manager() -> None:
    global _DEFAULT_VISUAL_MGR
    with _LOCK:
        _DEFAULT_VISUAL_MGR = None


__all__ = [
    "VisualSessionManager",
    "get_visual_session_manager",
    "reset_visual_session_manager",
]
