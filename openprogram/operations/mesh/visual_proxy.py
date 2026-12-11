"""Cross-mesh remote visual runtime proxy & peer-hosted visual driver lifecycle."""
from __future__ import annotations

import contextlib
import json
import logging
import math
import secrets
import threading
from typing import Any
from urllib.parse import quote

import httpx

from openprogram.host.backend.mesh import MeshExecutionBackend, MeshRelayRpcHook
from openprogram.host.backend.visual_runtime import (
    ALLOWED_CDP_METHODS,
    BLOCKED_CDP_METHODS,
    VisualFrame,
    VisualRuntimeDriver,
    VisualSnapshot,
    create_visual_driver,
    scrub_visual_text,
    validate_visual_url,
)
from openprogram.operations.mesh.remote_ops import audit_denied_remote_op
from openprogram.state.mesh_state import MeshStateStore

_log = logging.getLogger(__name__)
_MAX_PEER_VISUAL_SESSIONS = 32
_MAX_SESSIONS_PER_PEER = 8
_MAX_VISUAL_STATE_BYTES = 512 * 1024
_MAX_STATE_MAP_ENTRIES = 256


def _sanitize_visual_state(state: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    if not isinstance(state, dict):
        raise ValueError("visual state must be an object")
    raw_bytes = json.dumps(state, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    if len(raw_bytes) > _MAX_VISUAL_STATE_BYTES:
        raise ValueError(f"visual state exceeds max {_MAX_VISUAL_STATE_BYTES} bytes")

    def _clean_kv(mapping: Any) -> dict[str, str]:
        if not isinstance(mapping, dict):
            return {}
        out: dict[str, str] = {}
        for idx, (k, v) in enumerate(mapping.items()):
            if idx >= _MAX_STATE_MAP_ENTRIES:
                break
            ks = str(k or "").strip()[:128]
            if not ks:
                continue
            out[ks] = scrub_visual_text(str(v if v is not None else "")[:4096])
        return out

    clean: dict[str, Any] = {}
    if not partial or ("cookies" in state and isinstance(state.get("cookies"), dict)):
        clean["cookies"] = _clean_kv(state.get("cookies"))
    if not partial or ("local_storage" in state and isinstance(state.get("local_storage"), dict)):
        clean["local_storage"] = _clean_kv(state.get("local_storage"))
    raw_url = state.get("last_url")
    if raw_url is not None and str(raw_url).strip():
        clean["last_url"] = validate_visual_url(str(raw_url).strip())
    elif not partial:
        clean["last_url"] = "about:blank"

    vp = state.get("viewport")
    if isinstance(vp, dict):
        vw = vp.get("width")
        vh = vp.get("height")
        if (
            isinstance(vw, int)
            and not isinstance(vw, bool)
            and isinstance(vh, int)
            and not isinstance(vh, bool)
        ):
            clean["viewport"] = {
                "width": max(320, min(4096, vw)),
                "height": max(240, min(4096, vh)),
            }

    exp_at = state.get("exported_at")
    if isinstance(exp_at, (int, float)) and not isinstance(exp_at, bool) and math.isfinite(float(exp_at)):
        clean["exported_at"] = float(exp_at)
    return clean


def _frame_from_dict(raw: dict[str, Any]) -> VisualFrame:
    return VisualFrame(
        seq=int(raw.get("seq") or 1),
        width=int(raw.get("width") or 1280),
        height=int(raw.get("height") or 800),
        mime_type=str(raw.get("mime_type") or "image/png"),
        data_b64=str(raw.get("data_b64") or ""),
        digest=str(raw.get("digest") or ""),
        delta_changed=bool(raw.get("delta_changed", True)),
        url=str(raw.get("url") or "about:blank"),
        title=str(raw.get("title") or ""),
        captured_at=float(raw.get("captured_at") or 0.0),
    )


def _snapshot_from_dict(raw: dict[str, Any]) -> VisualSnapshot:
    frame_doc = raw.get("frame") if isinstance(raw.get("frame"), dict) else {}
    return VisualSnapshot(
        frame=_frame_from_dict(frame_doc),
        url=str(raw.get("url") or "about:blank"),
        title=str(raw.get("title") or ""),
        dom_hash=str(raw.get("dom_hash") or ""),
        dom_text=str(raw.get("dom_text") or ""),
        a11y_tree=list(raw.get("a11y_tree") or ()),
        interactive_refs=dict(raw.get("interactive_refs") or {}),
        captured_at=float(raw.get("captured_at") or 0.0),
    )


class RemoteMeshVisualDriver(VisualRuntimeDriver):
    """Proxies visual browser/desktop commands & CDP over HTTP or E2EE NAT relay to a paired peer."""

    driver_kind = "mesh_remote"

    def __init__(
        self,
        *,
        node_id: str,
        mode: str = "cdp_browser",
        viewport_width: int = 1280,
        viewport_height: int = 800,
        initial_url: str = "about:blank",
        store: MeshStateStore | None = None,
        transport: httpx.BaseTransport | None = None,
        rpc_fallback: MeshRelayRpcHook | None = None,
        route: str | None = None,
        token: str | None = None,
    ) -> None:
        self.node_id = str(node_id or "").strip()
        if not self.node_id:
            raise ValueError("node_id is required for RemoteMeshVisualDriver")
        self._mode = mode
        self._width = max(320, min(int(viewport_width), 4096))
        self._height = max(240, min(int(viewport_height), 4096))
        self._initial_url = validate_visual_url(initial_url)
        self._backend = MeshExecutionBackend(
            self.node_id,
            "default",
            route=route,
            token=token,
            store=store,
            transport=transport,
            rpc_fallback=rpc_fallback,
        )
        self._lock = threading.RLock()
        self._remote_visual_id: str | None = None
        self._last_frame: VisualFrame | None = None
        self._closed = False

    def _call(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        path = f"/api/mesh/nodes/{quote(self.node_id, safe='')}/visual/{quote(op, safe='')}"
        status, data = self._backend._request_json("POST", path, body)
        if status == 403:
            raise PermissionError(str(data.get("error") or "mesh visual forbidden"))
        if status == 404:
            raise FileNotFoundError(str(data.get("error") or f"remote visual session not found: {op}"))
        if status >= 400:
            raise RuntimeError(str(data.get("error") or f"mesh visual {op} HTTP {status}"))
        return data

    def start(self) -> None:
        with self._lock:
            if self._remote_visual_id is not None and not self._closed:
                return
            res = self._call(
                "open",
                {
                    "mode": self._mode,
                    "viewport_width": self._width,
                    "viewport_height": self._height,
                    "initial_url": self._initial_url,
                },
            )
            rvid = str(res.get("remote_visual_id") or "").strip()
            if not rvid:
                raise RuntimeError("remote peer did not return remote_visual_id")
            self._remote_visual_id = rvid
            self._closed = False
            if isinstance(res.get("frame"), dict):
                self._last_frame = _frame_from_dict(res["frame"])

    def stop(self) -> None:
        with self._lock:
            rvid = self._remote_visual_id
            self._remote_visual_id = None
            self._closed = True
        if rvid:
            with contextlib.suppress(Exception):
                self._call("close", {"remote_visual_id": rvid})

    def _ensure_started(self) -> str:
        with self._lock:
            if self._closed:
                raise RuntimeError("remote visual driver is closed")
            if self._remote_visual_id is None:
                self.start()
            assert self._remote_visual_id is not None
            return self._remote_visual_id

    def capture_frame(self, *, only_if_changed: bool = False) -> VisualFrame | None:
        with self._lock:
            prev_digest = self._last_frame.digest if self._last_frame is not None else None
        snap = self.capture_snapshot()
        if only_if_changed and prev_digest is not None and snap.frame.digest == prev_digest:
            return None
        return snap.frame

    def capture_snapshot(
        self,
        *,
        workspace_id: str = "default",
        reuse_last_frame: bool = False,
    ) -> VisualSnapshot:
        del reuse_last_frame
        rvid = self._ensure_started()
        res = self._call(
            "snapshot",
            {"remote_visual_id": rvid, "workspace_id": workspace_id},
        )
        snap = _snapshot_from_dict(res.get("snapshot") if isinstance(res.get("snapshot"), dict) else res)
        with self._lock:
            self._last_frame = snap.frame
        return snap

    def execute_action(
        self,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        rvid = self._ensure_started()
        act = str(action or "").strip().lower()
        params = dict(args or {})
        if act == "navigate":
            validate_visual_url(str(params.get("url") or ""))
        res = self._call(
            "action",
            {
                "remote_visual_id": rvid,
                "action": act,
                "args": params,
                "workspace_id": workspace_id,
            },
        )
        out = dict(res.get("result") if isinstance(res.get("result"), dict) else res)
        frame_doc = res.get("frame") or out.get("frame")
        if isinstance(frame_doc, dict):
            with self._lock:
                self._last_frame = _frame_from_dict(frame_doc)
        return out

    def execute_cdp(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        meth = str(method or "").strip()
        if not meth or meth not in ALLOWED_CDP_METHODS or meth in BLOCKED_CDP_METHODS:
            raise PermissionError(f"blocked CDP method: {meth}")
        rvid = self._ensure_started()
        res = self._call(
            "cdp",
            {
                "remote_visual_id": rvid,
                "method": meth,
                "params": dict(params or {}),
                "workspace_id": workspace_id,
            },
        )
        return dict(res.get("cdp_result") if isinstance(res.get("cdp_result"), dict) else res)

    def export_profile_state(self) -> dict[str, Any]:
        with self._lock:
            rvid = self._remote_visual_id
            closed = self._closed
        if rvid and not closed:
            res = self._call("export_state", {"remote_visual_id": rvid})
            state = res.get("state")
            if isinstance(state, dict):
                return _sanitize_visual_state(state)
        return {"cookies": {}, "local_storage": {}, "last_url": self._initial_url}

    def import_profile_state(self, state: dict[str, Any]) -> None:
        clean_state = _sanitize_visual_state(state, partial=True)
        rvid = self._ensure_started()
        self._call("import_state", {"remote_visual_id": rvid, "state": clean_state})


class MeshPeerVisualHost:
    """In-process registry of visual drivers hosted on behalf of trusted paired mesh peers."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._sessions: dict[str, tuple[str, VisualRuntimeDriver]] = {}

    def open(
        self,
        *,
        origin_node_id: str,
        mode: str = "cdp_browser",
        viewport_width: int = 1280,
        viewport_height: int = 800,
        initial_url: str = "about:blank",
    ) -> dict[str, Any]:
        drv = create_visual_driver(
            mode,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            initial_url=initial_url,
        )
        old_to_stop: list[VisualRuntimeDriver] = []
        try:
            drv.start()
            frame = drv.capture_frame(only_if_changed=False)
            assert frame is not None
            rvid = f"mvis_{secrets.token_hex(8)}"
            orig = str(origin_node_id)
            with self._lock:
                peer_ids = [k for k, v in self._sessions.items() if v[0] == orig]
                while len(peer_ids) >= _MAX_SESSIONS_PER_PEER:
                    evict_id = peer_ids.pop(0)
                    _, popped = self._sessions.pop(evict_id)
                    old_to_stop.append(popped)
                while len(self._sessions) >= _MAX_PEER_VISUAL_SESSIONS:
                    oldest_id = next(iter(self._sessions))
                    _, popped = self._sessions.pop(oldest_id)
                    old_to_stop.append(popped)
                self._sessions[rvid] = (orig, drv)
        except Exception:
            with contextlib.suppress(Exception):
                drv.stop()
            raise
        for old_drv in old_to_stop:
            with contextlib.suppress(Exception):
                old_drv.stop()
        return {"ok": True, "remote_visual_id": rvid, "frame": frame.to_dict()}

    def _require(self, rvid: str, origin_node_id: str) -> VisualRuntimeDriver:
        with self._lock:
            entry = self._sessions.get(rvid)
        if entry is None:
            raise FileNotFoundError(f"remote visual session {rvid!r} not found")
        owner_nid, drv = entry
        if owner_nid != str(origin_node_id):
            raise PermissionError("remote visual session belongs to another peer")
        return drv

    def action(self, rvid: str, *, origin_node_id: str, action: str, args: dict[str, Any], workspace_id: str) -> dict[str, Any]:
        drv = self._require(rvid, origin_node_id)
        res = drv.execute_action(action, args, workspace_id=workspace_id)
        return {"ok": True, "result": res, "frame": res.get("frame")}

    def snapshot(self, rvid: str, *, origin_node_id: str, workspace_id: str) -> dict[str, Any]:
        drv = self._require(rvid, origin_node_id)
        snap = drv.capture_snapshot(workspace_id=workspace_id)
        return {"ok": True, "snapshot": snap.to_dict()}

    def cdp(self, rvid: str, *, origin_node_id: str, method: str, params: dict[str, Any], workspace_id: str) -> dict[str, Any]:
        drv = self._require(rvid, origin_node_id)
        res = drv.execute_cdp(method, params, workspace_id=workspace_id)
        return {"ok": True, "cdp_result": res}

    def export_state(
        self,
        rvid: str = "",
        *,
        origin_node_id: str = "",
        session_id: str | None = None,
        caller_node_id: str | None = None,
    ) -> dict[str, Any]:
        eff_rvid = str(rvid or session_id or "").strip()
        eff_origin = str(origin_node_id or caller_node_id or "").strip()
        drv = self._require(eff_rvid, eff_origin)
        raw_state = drv.export_profile_state() if hasattr(drv, "export_profile_state") else {}
        if not isinstance(raw_state, dict):
            raw_state = {}
        state_copy = dict(raw_state)
        if not state_copy.get("last_url") and getattr(drv, "_url", None):
            state_copy["last_url"] = getattr(drv, "_url")
        if "viewport" not in state_copy and getattr(drv, "_width", None) and getattr(drv, "_height", None):
            state_copy["viewport"] = {
                "width": int(getattr(drv, "_width")),
                "height": int(getattr(drv, "_height")),
            }
        clean_state = _sanitize_visual_state(state_copy)
        return {"ok": True, "remote_visual_id": eff_rvid, "state": clean_state}

    def import_state(
        self,
        rvid: str = "",
        *,
        origin_node_id: str = "",
        state: dict[str, Any],
        session_id: str | None = None,
        caller_node_id: str | None = None,
    ) -> dict[str, Any]:
        eff_rvid = str(rvid or session_id or "").strip()
        eff_origin = str(origin_node_id or caller_node_id or "").strip()
        drv = self._require(eff_rvid, eff_origin)
        clean_state = _sanitize_visual_state(state, partial=True)
        if hasattr(drv, "import_profile_state"):
            drv.import_profile_state(clean_state)
        last_url = str(clean_state.get("last_url") or "").strip()
        navigate_ok = True
        navigate_error: str | None = None
        if last_url and last_url != "about:blank":
            try:
                drv.execute_action("navigate", {"url": last_url})
            except Exception as exc:
                navigate_ok = False
                navigate_error = f"{type(exc).__name__}: {exc}"
        out: dict[str, Any] = {
            "ok": True,
            "remote_visual_id": eff_rvid,
            "imported": True,
            "last_url": last_url or "about:blank",
            "navigate_ok": navigate_ok,
        }
        if navigate_error is not None:
            out["navigate_error"] = navigate_error
        return out

    def close(self, rvid: str, *, origin_node_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._sessions.get(rvid)
            if entry is None:
                return {"ok": True, "closed": False}
            if entry[0] != str(origin_node_id):
                raise PermissionError("remote visual session belongs to another peer")
            self._sessions.pop(rvid, None)
            drv = entry[1]
        with contextlib.suppress(Exception):
            drv.stop()
        return {"ok": True, "closed": True}

    def revoke_peer(self, node_id: str) -> int:
        nid = str(node_id or "").strip()
        if not nid:
            return 0
        dropped: list[VisualRuntimeDriver] = []
        with self._lock:
            for rvid in [k for k, v in self._sessions.items() if v[0] == nid]:
                dropped.append(self._sessions.pop(rvid)[1])
        for drv in dropped:
            with contextlib.suppress(Exception):
                drv.stop()
        return len(dropped)


_HOST_LOCK = threading.Lock()
_DEFAULT_PEER_VISUAL_HOST: MeshPeerVisualHost | None = None


def get_mesh_peer_visual_host() -> MeshPeerVisualHost:
    global _DEFAULT_PEER_VISUAL_HOST
    with _HOST_LOCK:
        if _DEFAULT_PEER_VISUAL_HOST is None:
            _DEFAULT_PEER_VISUAL_HOST = MeshPeerVisualHost()
        return _DEFAULT_PEER_VISUAL_HOST


def reset_mesh_peer_visual_host() -> None:
    global _DEFAULT_PEER_VISUAL_HOST
    with _HOST_LOCK:
        host = _DEFAULT_PEER_VISUAL_HOST
        _DEFAULT_PEER_VISUAL_HOST = None
    if host is not None:
        with host._lock:
            drvs = [v[1] for v in host._sessions.values()]
            host._sessions.clear()
        for drv in drvs:
            with contextlib.suppress(Exception):
                drv.stop()


def handle_local_mesh_visual_op(
    coord: Any,
    *,
    op: str,
    body: dict[str, Any],
    origin_node_id: str,
) -> dict[str, Any]:
    """Handle inbound peer visual control operations on the local node."""
    del coord
    act = str(op or "").strip().lower()
    host = get_mesh_peer_visual_host()
    if act == "open":
        return host.open(
            origin_node_id=origin_node_id,
            mode=str(body.get("mode") or "cdp_browser"),
            viewport_width=int(body.get("viewport_width") or 1280),
            viewport_height=int(body.get("viewport_height") or 800),
            initial_url=str(body.get("initial_url") or "about:blank"),
        )
    rvid = str(body.get("remote_visual_id") or "").strip()
    if not rvid:
        raise ValueError("remote_visual_id is required")
    ws = str(body.get("workspace_id") or "default").strip() or "default"
    try:
        if act == "action":
            return host.action(
                rvid,
                origin_node_id=origin_node_id,
                action=str(body.get("action") or ""),
                args=body.get("args") if isinstance(body.get("args"), dict) else {},
                workspace_id=ws,
            )
        if act == "snapshot":
            return host.snapshot(rvid, origin_node_id=origin_node_id, workspace_id=ws)
        if act == "cdp":
            return host.cdp(
                rvid,
                origin_node_id=origin_node_id,
                method=str(body.get("method") or ""),
                params=body.get("params") if isinstance(body.get("params"), dict) else {},
                workspace_id=ws,
            )
        if act == "export_state":
            return host.export_state(rvid, origin_node_id=origin_node_id)
        if act == "import_state":
            return host.import_state(
                rvid,
                origin_node_id=origin_node_id,
                state=body.get("state") if isinstance(body.get("state"), dict) else {},
            )
        if act == "close":
            return host.close(rvid, origin_node_id=origin_node_id)
    except PermissionError:
        audit_denied_remote_op(
            f"visual_{act}",
            origin_node_id=origin_node_id,
            detail=f"peer visual {act} denied on {rvid}",
        )
        raise
    raise ValueError(f"unsupported mesh visual op: {op!r}")


__all__ = [
    "MeshPeerVisualHost",
    "RemoteMeshVisualDriver",
    "get_mesh_peer_visual_host",
    "handle_local_mesh_visual_op",
    "reset_mesh_peer_visual_host",
]
