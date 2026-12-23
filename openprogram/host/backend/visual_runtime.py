"""Headless Chromium CDP, Xvfb virtual desktop & deterministic VirtualViewport visual runtime."""
from __future__ import annotations

import base64
import contextlib
from dataclasses import asdict, dataclass, field
import hashlib
import html
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable
from urllib.parse import urlsplit
import zlib

import httpx

from openprogram.host._platform.own_browser import own_profile_arguments
from openprogram.host.sandbox.network_policy import EgressPolicyEvaluator
from openprogram.host.security.url_policy import URLPolicyError, resolve_all
from openprogram.state.secrets.removal import SECRET_PATTERNS, remove_secrets

_log = logging.getLogger(__name__)

VALID_VISUAL_MODES = frozenset({"cdp_browser", "xvfb_desktop"})
BLOCKED_CDP_METHODS = frozenset({
    "Browser.setDownloadBehavior",
    "Browser.close",
    "Browser.crash",
    "SystemInfo.getProcessInfo",
    "SystemInfo.getInfo",
    "Page.setDownloadBehavior",
})
ALLOWED_CDP_METHODS = frozenset({
    "Page.navigate",
    "Page.reload",
    "Page.captureScreenshot",
    "DOM.getDocument",
    "Accessibility.getFullAXTree",
    "Input.dispatchMouseEvent",
    "Input.dispatchKeyEvent",
    "Input.insertText",
    "Emulation.setDeviceMetricsOverride",
    "Runtime.evaluate",
})
_ALLOWED_SCHEMES = frozenset({"http", "https"})
_BLOCKED_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})
_VALID_REF_RE = re.compile(r"^@?([A-Za-z0-9_-]{1,32})$")
_VALID_X11_DISPLAY_RE = re.compile(r"^:[0-9]{1,4}(?:\.[0-9]{1,2})?$")
_VALID_X11_KEYSYM_RE = re.compile(r"^[A-Za-z0-9_+:-]{1,64}$")
_XVFB_DISPLAY_LOCK = threading.Lock()
_XVFB_NEXT_DISPLAY = 99
_INTERACTIVE_AX_ROLES = frozenset({
    "button",
    "link",
    "textbox",
    "searchbox",
    "combobox",
    "checkbox",
    "radio",
    "menuitem",
    "tab",
    "switch",
})


def _validate_loopback_cdp_ws_url(raw_url: str) -> str:
    """Ensure CDP WebSocket URL targets strictly a loopback address without credentials."""
    text = str(raw_url or "").strip()
    if not text:
        raise ValueError("cdp_ws_url must not be empty")
    parsed = urlsplit(text)
    if (parsed.scheme or "").lower() not in {"ws", "wss"}:
        raise PermissionError(f"blocked CDP WebSocket scheme: {parsed.scheme!r}")
    if parsed.username or parsed.password or not parsed.netloc:
        raise PermissionError("invalid or credentialed CDP WebSocket URL is forbidden")
    host = (parsed.hostname or "").strip().strip("[]").lower()
    if host not in {"localhost", "localhost.localdomain"}:
        try:
            addr = ipaddress.ip_address(host)
        except ValueError as exc:
            raise PermissionError(f"non-loopback CDP WebSocket host is forbidden: {host!r}") from exc
        canon = addr.ipv4_mapped if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None else addr
        if not canon.is_loopback:
            raise PermissionError(f"non-loopback CDP WebSocket host is forbidden: {host!r}")
    return text


def _pick_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def scrub_visual_text(text: str, *, workspace_id: str = "default") -> str:
    """Scrub secret patterns and workspace DLP matches from visual text/clipboard/DOM."""
    raw = str(text or "")
    if not raw:
        return ""
    scrubbed = remove_secrets(raw)
    try:
        from openprogram.state.safeguards import dlp as _dlp

        engine = _dlp.get_dlp_engine()
        if engine.is_active(workspace_id=workspace_id):
            res = engine.inspect_text(
                scrubbed,
                direction="output",
                tool_name="visual_runtime",
                workspace_id=workspace_id,
                record_audit=False,
            )
            if res.blocked:
                return "[DLP BLOCKED]"
            if res.matched:
                scrubbed = res.sanitized_text
    except Exception:
        _log.debug("dlp visual scrub fallback", exc_info=True)
    for pat in SECRET_PATTERNS:
        scrubbed = pat.sub("[REDACTED]", scrubbed)
    return scrubbed


def _scrub_cdp_value(val: Any, *, workspace_id: str) -> Any:
    if isinstance(val, str):
        return scrub_visual_text(val, workspace_id=workspace_id)
    if isinstance(val, list):
        return [_scrub_cdp_value(item, workspace_id=workspace_id) for item in val]
    if isinstance(val, dict):
        return {k: _scrub_cdp_value(v, workspace_id=workspace_id) for k, v in val.items()}
    return val


def _minimal_subprocess_env(*extra: tuple[str, str]) -> dict[str, str]:
    """Return a minimal sanitized subprocess environment free of host secrets/credentials."""
    env: dict[str, str] = {}
    for k in ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "XDG_RUNTIME_DIR"):
        v = os.environ.get(k)
        if v is not None:
            env[k] = v
    if "PATH" not in env:
        env["PATH"] = "/usr/local/bin:/usr/bin:/bin"
    for k, v in extra:
        env[k] = v
    return env


def _allocate_xvfb_display() -> str:
    with _XVFB_DISPLAY_LOCK:
        global _XVFB_NEXT_DISPLAY
        for _ in range(100):
            num = _XVFB_NEXT_DISPLAY
            _XVFB_NEXT_DISPLAY = 99 if num >= 198 else num + 1
            if not Path(f"/tmp/.X{num}-lock").exists():
                return f":{num}"
        return ":99"


def validate_visual_url(
    url: str,
    *,
    egress_evaluator: EgressPolicyEvaluator | None = None,
) -> str:
    """Validate visual navigation URL against SSRF, metadata, private IP, and unsafe scheme rules."""
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("url must not be empty")
    if raw.lower() == "about:blank":
        return "about:blank"
    parts = urlsplit(raw)
    scheme = (parts.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise PermissionError(f"blocked visual URL scheme: {scheme or '<empty>'}")
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise ValueError("visual URL must include a hostname")
    if parts.username or parts.password:
        raise PermissionError("embedded credentials in visual URL are forbidden")
    port = parts.port or (443 if scheme == "https" else 80)

    resolved_ips: tuple[str, ...] = ()
    dns_failed = False
    try:
        ipaddress.ip_address(host)
        resolved_ips = (host,)
    except ValueError:
        try:
            resolved_ips = tuple(resolve_all(host, port))
        except URLPolicyError as exc:
            raise PermissionError(f"visual egress blocked (dns policy): {host}:{port}") from exc
        except OSError:
            resolved_ips = ()
            dns_failed = True

    is_rfc2606_mock = (
        host.endswith(".example")
        or host in {"example.com", "example.org", "example.net"}
        or host.endswith((".example.com", ".example.org", ".example.net"))
    )
    if (dns_failed or not resolved_ips) and not is_rfc2606_mock and egress_evaluator is None:
        raise PermissionError(f"visual egress blocked (dns_resolution_failed): {host}:{port}")

    if egress_evaluator is not None:
        decision = egress_evaluator.evaluate(host, port=port, resolved_ips=resolved_ips or None)
        if not decision.allowed:
            raise PermissionError(f"visual egress blocked ({decision.reason}): {host}:{port}")
        if (dns_failed or not resolved_ips) and not is_rfc2606_mock:
            raise PermissionError(f"visual egress blocked (dns_resolution_failed): {host}:{port}")
        return raw

    if host in _BLOCKED_HOSTNAMES or host.endswith(".localhost") or host.endswith(".local"):
        raise PermissionError(f"visual egress blocked (loopback/local hostname): {host}")
    evaluator = EgressPolicyEvaluator(
        allowed_domains=None,
        allowed_ports=(80, 443, 8080, 8443),
        block_private_ips=True,
        default_deny=False,
    )
    decision = evaluator.evaluate(host, port=port, resolved_ips=resolved_ips or None)
    if not decision.allowed:
        raise PermissionError(f"visual egress blocked ({decision.reason}): {host}:{port}")
    return raw


def _make_minimal_png(width: int, height: int, *, seed_bytes: bytes) -> bytes:
    """Encode a tiny deterministic valid PNG image representing the current visual state."""
    w = max(8, min(int(width), 32))
    h = max(8, min(int(height), 32))
    digest = hashlib.sha256(seed_bytes).digest()
    r, g, b = digest[0], digest[1], digest[2]
    row = b"\x00" + bytes([r, g, b]) * w
    raw_scanlines = row * h
    compressed = zlib.compress(raw_scanlines, level=6)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


@dataclass(frozen=True)
class VisualFrame:
    """Single captured viewport frame with SHA-256 delta digest."""

    seq: int
    width: int
    height: int
    mime_type: str
    data_b64: str
    digest: str
    delta_changed: bool
    url: str
    title: str
    captured_at: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class VisualSnapshot:
    """Hybrid DOM + Accessibility-tree + visual frame snapshot."""

    frame: VisualFrame
    url: str
    title: str
    dom_hash: str
    dom_text: str
    a11y_tree: list[dict[str, Any]] = field(default_factory=list)
    interactive_refs: dict[str, dict[str, Any]] = field(default_factory=dict)
    captured_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "frame": self.frame.to_dict(),
            "url": self.url,
            "title": self.title,
            "dom_hash": self.dom_hash,
            "dom_text": self.dom_text,
            "a11y_tree": list(self.a11y_tree),
            "interactive_refs": dict(self.interactive_refs),
            "captured_at": self.captured_at,
        }


class VisualRuntimeDriver:
    """Base interface for sandbox browser/desktop visual drivers."""

    driver_kind: str = "base"

    def start(self) -> None:
        return None

    def stop(self) -> None:
        return None

    def capture_frame(self, *, only_if_changed: bool = False) -> VisualFrame | None:
        raise NotImplementedError

    def capture_snapshot(
        self,
        *,
        workspace_id: str = "default",
        reuse_last_frame: bool = False,
    ) -> VisualSnapshot:
        raise NotImplementedError

    def execute_action(
        self,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        raise NotImplementedError

    def execute_cdp(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        raise NotImplementedError

    def export_profile_state(self) -> dict[str, Any]:
        raise NotImplementedError

    def import_profile_state(self, state: dict[str, Any]) -> None:
        raise NotImplementedError


class VirtualViewportDriver(VisualRuntimeDriver):
    """Deterministic in-memory browser & desktop viewport driver for headless/sandbox parity."""

    driver_kind = "virtual_viewport"

    def __init__(
        self,
        *,
        mode: str = "cdp_browser",
        viewport_width: int = 1280,
        viewport_height: int = 800,
        initial_url: str = "about:blank",
        egress_evaluator: EgressPolicyEvaluator | None = None,
    ) -> None:
        if mode not in VALID_VISUAL_MODES:
            raise ValueError(f"unsupported visual mode: {mode!r}")
        self._mode = mode
        self._width = max(320, min(int(viewport_width), 4096))
        self._height = max(240, min(int(viewport_height), 4096))
        self._egress = egress_evaluator
        self._lock = threading.RLock()
        self._started = False
        self._closed = False
        self._seq = 0
        self._last_digest: str | None = None
        self._url = validate_visual_url(initial_url, egress_evaluator=egress_evaluator)
        self._title = "New Tab" if mode == "cdp_browser" else "OpenProgram Virtual Desktop"
        self._dom_html = "<html><body><h1>Ready</h1></body></html>"
        self._dom_text = "Ready"
        self._scroll_x = 0
        self._scroll_y = 0
        self._cursor_x = 0
        self._cursor_y = 0
        self._clipboard = ""
        self._cookies: dict[str, str] = {}
        self._local_storage: dict[str, str] = {}
        self._interactive_refs: dict[str, dict[str, Any]] = {
            "e1": {"ref": "e1", "role": "button", "name": "Continue", "x": 160, "y": 120, "value": ""},
            "e2": {"ref": "e2", "role": "textbox", "name": "Input", "x": 160, "y": 180, "value": ""},
        }
        self._events: list[dict[str, Any]] = []
        self._last_frame: VisualFrame | None = None

    def start(self) -> None:
        with self._lock:
            self._started = True
            self._closed = False

    def stop(self) -> None:
        with self._lock:
            self._closed = True
            self._started = False

    def load_page(
        self,
        *,
        url: str,
        title: str = "",
        html_content: str = "",
        text_content: str = "",
        interactive_refs: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        clean_url = validate_visual_url(url, egress_evaluator=self._egress)
        with self._lock:
            self._url = clean_url
            if title:
                self._title = str(title)[:256]
            if html_content:
                self._dom_html = str(html_content)
                stripped = re.sub(r"<[^>]+>", " ", self._dom_html)
                self._dom_text = html.unescape(re.sub(r"\s+", " ", stripped)).strip()
            elif text_content:
                self._dom_text = str(text_content)
                self._dom_html = f"<html><body><p>{html.escape(self._dom_text)}</p></body></html>"
            if interactive_refs is not None:
                self._interactive_refs = {str(k): dict(v) for k, v in interactive_refs.items()}

    def _state_signature(self) -> str:
        payload = {
            "mode": self._mode,
            "w": self._width,
            "h": self._height,
            "url": self._url,
            "title": self._title,
            "dom_text": self._dom_text,
            "scroll": [self._scroll_x, self._scroll_y],
            "cursor": [self._cursor_x, self._cursor_y],
            "refs": self._interactive_refs,
            "events_len": len(self._events),
        }
        return hashlib.sha256(str(payload).encode("utf-8")).hexdigest()

    def capture_frame(self, *, only_if_changed: bool = False) -> VisualFrame | None:
        with self._lock:
            sig = self._state_signature()
            changed = sig != self._last_digest
            if only_if_changed and not changed and self._last_frame is not None:
                return None
            self._seq += 1
            png_bytes = _make_minimal_png(self._width, self._height, seed_bytes=sig.encode("ascii"))
            frame = VisualFrame(
                seq=self._seq,
                width=self._width,
                height=self._height,
                mime_type="image/png",
                data_b64=base64.b64encode(png_bytes).decode("ascii"),
                digest=sig,
                delta_changed=changed,
                url=self._url,
                title=self._title,
                captured_at=time.time(),
            )
            self._last_digest = sig
            self._last_frame = frame
            return frame

    def capture_snapshot(
        self,
        *,
        workspace_id: str = "default",
        reuse_last_frame: bool = False,
    ) -> VisualSnapshot:
        with self._lock:
            frame = (
                self._last_frame
                if reuse_last_frame and self._last_frame is not None
                else self.capture_frame(only_if_changed=False)
            )
            assert frame is not None
            clean_text = scrub_visual_text(self._dom_text, workspace_id=workspace_id)
            a11y = [
                {
                    "ref": ref_id,
                    "role": item.get("role", "generic"),
                    "name": scrub_visual_text(str(item.get("name") or ""), workspace_id=workspace_id),
                    "value": scrub_visual_text(str(item.get("value") or ""), workspace_id=workspace_id),
                    "x": int(item.get("x") or 0),
                    "y": int(item.get("y") or 0),
                }
                for ref_id, item in sorted(self._interactive_refs.items())
            ]
            dom_hash = hashlib.sha256(self._dom_html.encode("utf-8")).hexdigest()
            return VisualSnapshot(
                frame=frame,
                url=self._url,
                title=self._title,
                dom_hash=dom_hash,
                dom_text=clean_text,
                a11y_tree=a11y,
                interactive_refs={item["ref"]: item for item in a11y},
                captured_at=frame.captured_at,
            )

    def _resolve_target(self, args: dict[str, Any]) -> tuple[str | None, int, int]:
        raw_ref = args.get("ref")
        if isinstance(raw_ref, str) and raw_ref.strip():
            m = _VALID_REF_RE.fullmatch(raw_ref.strip())
            if not m:
                raise ValueError(f"invalid element ref: {raw_ref!r}")
            key = m.group(1)
            elem = self._interactive_refs.get(key)
            if elem is None:
                raise KeyError(f"element ref not found: {key!r}")
            return key, int(elem.get("x", 0)), int(elem.get("y", 0))
        x = max(0, min(int(args.get("x", self._cursor_x)), self._width))
        y = max(0, min(int(args.get("y", self._cursor_y)), self._height))
        return None, x, y

    def execute_action(
        self,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        act = str(action or "").strip().lower()
        params = dict(args or {})
        if not act:
            raise ValueError("action is required")
        with self._lock:
            if self._closed:
                raise RuntimeError("visual driver is closed")
            outcome: dict[str, Any] = {"action": act, "ok": True}
            if act == "navigate":
                url = validate_visual_url(str(params.get("url") or ""), egress_evaluator=self._egress)
                self._url = url
                if isinstance(params.get("title"), str) and params["title"].strip():
                    self._title = str(params["title"]).strip()[:256]
                else:
                    parsed = urlsplit(url)
                    self._title = parsed.hostname or url
                if isinstance(params.get("html"), str):
                    self.load_page(
                        url=url,
                        title=self._title,
                        html_content=params["html"],
                        interactive_refs=params.get("interactive_refs")
                        if isinstance(params.get("interactive_refs"), dict)
                        else None,
                    )
                elif isinstance(params.get("text"), str):
                    self.load_page(
                        url=url,
                        title=self._title,
                        text_content=params["text"],
                        interactive_refs=params.get("interactive_refs")
                        if isinstance(params.get("interactive_refs"), dict)
                        else None,
                    )
                outcome["url"] = self._url
                outcome["title"] = self._title
            elif act in {"click", "double_click", "move"}:
                ref_key, x, y = self._resolve_target(params)
                self._cursor_x = x
                self._cursor_y = y
                if ref_key is not None:
                    self._interactive_refs[ref_key]["clicked"] = True
                outcome.update({"ref": ref_key, "x": x, "y": y})
            elif act == "type":
                text = str(params.get("text") or "")
                ref_key, x, y = self._resolve_target(params)
                self._cursor_x = x
                self._cursor_y = y
                if ref_key is not None:
                    self._interactive_refs[ref_key]["value"] = text
                outcome.update(
                    {
                        "ref": ref_key,
                        "x": x,
                        "y": y,
                        "typed_len": len(text),
                        "text_scrubbed": scrub_visual_text(text, workspace_id=workspace_id),
                    }
                )
            elif act == "keypress":
                key = str(params.get("key") or "").strip()
                if not key:
                    raise ValueError("key is required for keypress")
                outcome["key"] = key[:64]
            elif act == "scroll":
                dx = max(-4000, min(int(params.get("dx", 0)), 4000))
                dy = max(-4000, min(int(params.get("dy", 0)), 4000))
                self._scroll_x = max(0, self._scroll_x + dx)
                self._scroll_y = max(0, self._scroll_y + dy)
                outcome.update({"scroll_x": self._scroll_x, "scroll_y": self._scroll_y})
            elif act == "clipboard_paste":
                raw_clip = str(params.get("text") or "")
                self._clipboard = scrub_visual_text(raw_clip, workspace_id=workspace_id)
                outcome["clipboard_len"] = len(self._clipboard)
            elif act == "set_cookie":
                name = str(params.get("name") or "").strip()
                value = str(params.get("value") or "")
                if not name:
                    raise ValueError("cookie name is required")
                self._cookies[name[:128]] = value[:4096]
                outcome["cookie"] = name[:128]
            elif act == "set_storage":
                k = str(params.get("key") or "").strip()
                v = str(params.get("value") or "")
                if not k:
                    raise ValueError("storage key is required")
                self._local_storage[k[:128]] = v[:4096]
                outcome["storage_key"] = k[:128]
            elif act == "set_viewport":
                self._width = max(320, min(int(params.get("width", self._width)), 4096))
                self._height = max(240, min(int(params.get("height", self._height)), 4096))
                outcome.update({"width": self._width, "height": self._height})
            elif act == "wait":
                ms = max(0, min(int(params.get("ms", 100)), 10_000))
                if ms > 0:
                    time.sleep(min(max(0, ms), 10_000) / 1000.0)
                outcome["waited_ms"] = ms
            else:
                raise ValueError(f"unsupported visual action: {action!r}")

            self._events.append({"action": act, "ts": time.time()})
            if len(self._events) > 256:
                self._events = self._events[-256:]
            frame = self.capture_frame(only_if_changed=False)
            assert frame is not None
            outcome["frame"] = frame.to_dict()
            return outcome

    def execute_cdp(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        meth = str(method or "").strip()
        if not meth:
            raise ValueError("CDP method is required")
        if meth not in ALLOWED_CDP_METHODS or meth in BLOCKED_CDP_METHODS:
            raise PermissionError(f"blocked CDP method: {meth}")
        p = dict(params or {})
        with self._lock:
            if meth == "Page.navigate":
                res = self.execute_action("navigate", {"url": p.get("url", "")}, workspace_id=workspace_id)
                return {"frameId": "main", "url": res["url"]}
            if meth == "Page.captureScreenshot":
                frame = self.capture_frame(only_if_changed=False)
                assert frame is not None
                return {"data": frame.data_b64, "digest": frame.digest, "mimeType": frame.mime_type}
            if meth == "DOM.getDocument":
                snap = self.capture_snapshot(workspace_id=workspace_id)
                return {
                    "root": {
                        "documentURL": snap.url,
                        "title": snap.title,
                        "domHash": snap.dom_hash,
                        "nodeName": "#document",
                        "textPreview": snap.dom_text[:512],
                    }
                }
            if meth == "Runtime.evaluate":
                expr = str(p.get("expression") or "").strip()
                if expr == "document.title":
                    return {"result": {"type": "string", "value": self._title}}
                if expr == "location.href":
                    return {"result": {"type": "string", "value": self._url}}
                if expr == "document.cookie":
                    joined = "; ".join(f"{k}={v}" for k, v in sorted(self._cookies.items()))
                    return {
                        "result": {
                            "type": "string",
                            "value": scrub_visual_text(joined, workspace_id=workspace_id),
                        }
                    }
                return {"result": {"type": "string", "value": ""}}
            if meth == "Network.getCookies":
                return {
                    "cookies": [
                        {"name": k, "value": scrub_visual_text(v, workspace_id=workspace_id)}
                        for k, v in sorted(self._cookies.items())
                    ]
                }
            raise ValueError(f"unsupported CDP method: {meth}")

    def export_profile_state(self) -> dict[str, Any]:
        with self._lock:
            return {
                "cookies": dict(self._cookies),
                "local_storage": dict(self._local_storage),
                "last_url": self._url,
                "exported_at": time.time(),
            }

    def import_profile_state(self, state: dict[str, Any]) -> None:
        if not isinstance(state, dict):
            return
        with self._lock:
            cookies = state.get("cookies")
            if "cookies" in state and isinstance(cookies, dict):
                self._cookies = {str(k): str(v) for k, v in cookies.items()}
            ls = state.get("local_storage")
            if "local_storage" in state and isinstance(ls, dict):
                self._local_storage = {str(k): str(v) for k, v in ls.items()}


CdpTransportFn = Callable[[str, dict[str, Any]], dict[str, Any]]
X11CmdRunnerFn = Callable[[list[str], dict[str, str]], tuple[int, bytes, bytes]]


class CDPBrowserDriver(VirtualViewportDriver):
    """Headless Chromium CDP driver with live WebSocket/transport execution & safe virtual fallback."""

    driver_kind = "cdp_browser"

    def __init__(
        self,
        *,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        initial_url: str = "about:blank",
        egress_evaluator: EgressPolicyEvaluator | None = None,
        cdp_ws_url: str | None = None,
        chromium_binary: str | None = None,
        cdp_transport: CdpTransportFn | None = None,
        auto_launch: bool = False,
        ws_timeout_s: float = 10.0,
    ) -> None:
        super().__init__(
            mode="cdp_browser",
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            initial_url=initial_url,
            egress_evaluator=egress_evaluator,
        )
        self._cdp_ws_url = _validate_loopback_cdp_ws_url(cdp_ws_url) if cdp_ws_url else None
        self._chromium_binary = (
            chromium_binary
            or shutil.which("chromium")
            or shutil.which("google-chrome")
            or shutil.which("chromium-browser")
        )
        self._cdp_transport = cdp_transport
        self._auto_launch = bool(auto_launch)
        self._owned_tmp_dir: Path | None = None
        self._ws_timeout_s = max(1.0, float(ws_timeout_s))
        self._ws_conn: Any = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._cdp_msg_id = 0
        self._live_active = False

    def _connect_ws(self, ws_url: str) -> Any:
        from websockets.sync.client import connect as ws_connect

        clean = _validate_loopback_cdp_ws_url(ws_url)
        return ws_connect(clean, open_timeout=self._ws_timeout_s, close_timeout=2.0)

    def _spawn_headless_chromium(self) -> str:
        if not self._chromium_binary:
            raise RuntimeError("no chromium/chrome binary found on PATH")
        port = _pick_loopback_port()
        # A profile for this browser alone, removed by stop(); what outlives it is
        # exported as state (export_profile_state), never kept as an encrypted profile.
        uda = Path(tempfile.mkdtemp(prefix="op_cdp_"))
        os.chmod(uda, 0o700)
        self._owned_tmp_dir = uda
        cmd = [
            self._chromium_binary,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            # its profile holds nothing to keep secret: no key of the person's keychain
            "--use-mock-keychain",
            "--password-store=basic",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={uda}",
            *own_profile_arguments(),  # --use-mock-keychain or --password-store=basic
            f"--window-size={self._width},{self._height}",
            "about:blank",
        ]
        self._proc = subprocess.Popen(
            cmd,
            env=_minimal_subprocess_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + min(10.0, self._ws_timeout_s)
        ws_url = ""
        try:
            while time.monotonic() < deadline:
                if self._proc.poll() is not None:
                    raise RuntimeError(f"chromium exited early with code {self._proc.returncode}")
                with contextlib.suppress(Exception):
                    resp = httpx.get(f"http://127.0.0.1:{port}/json/list", timeout=1.0)
                    if resp.status_code == 200:
                        targets = resp.json()
                        if isinstance(targets, list):
                            for item in targets:
                                if isinstance(item, dict) and item.get("webSocketDebuggerUrl"):
                                    ws_url = str(item["webSocketDebuggerUrl"])
                                    break
                    if ws_url:
                        break
                time.sleep(0.1)
            if not ws_url:
                raise RuntimeError("timed out waiting for Chromium CDP webSocketDebuggerUrl")
            return _validate_loopback_cdp_ws_url(ws_url)
        except Exception:
            self.stop()
            raise

    def start(self) -> None:
        with self._lock:
            super().start()
            if self._cdp_transport is not None:
                self._live_active = True
                return
            try:
                ws_target = self._cdp_ws_url
                if not ws_target and self._auto_launch and self._chromium_binary:
                    ws_target = self._spawn_headless_chromium()
                    self._cdp_ws_url = ws_target
                if ws_target:
                    self._ws_conn = self._connect_ws(ws_target)
                    self._live_active = True
                    if self._url and self._url != "about:blank":
                        self._send_cdp_raw("Page.navigate", {"url": self._url})
            except Exception:
                self.stop()
                raise

    def stop(self) -> None:
        with self._lock:
            self._live_active = False
            conn = self._ws_conn
            self._ws_conn = None
            proc = self._proc
            self._proc = None
            tmp_dir = self._owned_tmp_dir
            self._owned_tmp_dir = None
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.terminate()
                proc.wait(timeout=3.0)
            if proc.poll() is None:
                with contextlib.suppress(Exception):
                    proc.kill()
        if tmp_dir is not None and tmp_dir.exists():
            with contextlib.suppress(OSError):
                shutil.rmtree(tmp_dir, ignore_errors=True)
        super().stop()

    def _send_cdp_raw(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        clean_params = dict(params or {})
        if self._cdp_transport is not None:
            res = self._cdp_transport(method, clean_params)
            return dict(res) if isinstance(res, dict) else {}
        if self._ws_conn is None:
            raise RuntimeError("CDP WebSocket is not connected")
        with self._lock:
            self._cdp_msg_id += 1
            msg_id = self._cdp_msg_id
            payload = json.dumps(
                {"id": msg_id, "method": method, "params": clean_params},
                separators=(",", ":"),
            )
            self._ws_conn.send(payload)
            deadline = time.monotonic() + self._ws_timeout_s
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise TimeoutError(f"CDP {method} response timed out after {self._ws_timeout_s}s")
                raw_msg = self._ws_conn.recv(timeout=min(0.5, remaining))
                msg = json.loads(raw_msg)
                if not isinstance(msg, dict) or msg.get("id") != msg_id:
                    continue
                if isinstance(msg.get("error"), dict):
                    raise RuntimeError(str(msg["error"].get("message") or msg["error"]))
                result = msg.get("result")
                return dict(result) if isinstance(result, dict) else {}

    def _eval_js_str(self, expr: str) -> str:
        res = self._send_cdp_raw(
            "Runtime.evaluate",
            {"expression": expr, "returnByValue": True},
        )
        inner = res.get("result")
        if isinstance(inner, dict) and "value" in inner and inner["value"] is not None:
            return str(inner["value"])
        return ""

    def capture_frame(self, *, only_if_changed: bool = False) -> VisualFrame | None:
        with self._lock:
            if not self._live_active:
                return super().capture_frame(only_if_changed=only_if_changed)
            shot = self._send_cdp_raw("Page.captureScreenshot", {"format": "png"})
            b64_data = str(shot.get("data") or "").strip()
            if not b64_data:
                return super().capture_frame(only_if_changed=only_if_changed)
            raw_png = base64.b64decode(b64_data.encode("ascii"), validate=False)
            sig = hashlib.sha256(raw_png).hexdigest()
            changed = sig != self._last_digest
            if only_if_changed and not changed and self._last_frame is not None:
                return None
            self._seq += 1
            frame = VisualFrame(
                seq=self._seq,
                width=self._width,
                height=self._height,
                mime_type="image/png",
                data_b64=base64.b64encode(raw_png).decode("ascii"),
                digest=sig,
                delta_changed=changed,
                url=self._url,
                title=self._title,
                captured_at=time.time(),
            )
            self._last_digest = sig
            self._last_frame = frame
            return frame

    def capture_snapshot(
        self,
        *,
        workspace_id: str = "default",
        reuse_last_frame: bool = False,
    ) -> VisualSnapshot:
        with self._lock:
            if not self._live_active:
                return super().capture_snapshot(workspace_id=workspace_id, reuse_last_frame=reuse_last_frame)
            live_url = self._eval_js_str("location.href")
            if live_url:
                self._url = live_url
            live_title = self._eval_js_str("document.title")
            if live_title:
                self._title = live_title[:256]
            live_text = self._eval_js_str("document.body ? document.body.innerText : ''")
            if live_text:
                self._dom_text = live_text
                self._dom_html = f"<html><body><pre>{html.escape(live_text)}</pre></body></html>"

            refs: dict[str, dict[str, Any]] = {}
            with contextlib.suppress(Exception):
                ax = self._send_cdp_raw("Accessibility.getFullAXTree", {"depth": 4})
                nodes = ax.get("nodes") if isinstance(ax, dict) else None
                if isinstance(nodes, list):
                    idx = 1
                    for node in nodes:
                        if not isinstance(node, dict) or idx > 64:
                            continue
                        role_obj = node.get("role")
                        role = str(
                            role_obj.get("value") if isinstance(role_obj, dict) else role_obj or ""
                        ).lower()
                        if role not in _INTERACTIVE_AX_ROLES:
                            continue
                        name_obj = node.get("name")
                        name = str(name_obj.get("value") if isinstance(name_obj, dict) else name_obj or "")
                        val_obj = node.get("value")
                        val = str(val_obj.get("value") if isinstance(val_obj, dict) else val_obj or "")
                        ref_key = f"e{idx}"
                        refs[ref_key] = {
                            "ref": ref_key,
                            "role": role,
                            "name": scrub_visual_text(name, workspace_id=workspace_id),
                            "value": scrub_visual_text(val, workspace_id=workspace_id),
                            "x": int(node.get("x") or 160),
                            "y": int(node.get("y") or (100 + idx * 24)),
                        }
                        idx += 1
            if refs:
                self._interactive_refs = refs

            frame = (
                self._last_frame
                if reuse_last_frame and self._last_frame is not None
                else self.capture_frame(only_if_changed=False)
            )
            assert frame is not None
            clean_text = scrub_visual_text(self._dom_text, workspace_id=workspace_id)
            a11y = [
                {
                    "ref": ref_id,
                    "role": item.get("role", "generic"),
                    "name": scrub_visual_text(str(item.get("name") or ""), workspace_id=workspace_id),
                    "value": scrub_visual_text(str(item.get("value") or ""), workspace_id=workspace_id),
                    "x": int(item.get("x") or 0),
                    "y": int(item.get("y") or 0),
                }
                for ref_id, item in sorted(self._interactive_refs.items())
            ]
            dom_hash = hashlib.sha256(self._dom_html.encode("utf-8")).hexdigest()
            return VisualSnapshot(
                frame=frame,
                url=self._url,
                title=self._title,
                dom_hash=dom_hash,
                dom_text=clean_text,
                a11y_tree=a11y,
                interactive_refs={item["ref"]: item for item in a11y},
                captured_at=frame.captured_at,
            )

    def execute_action(
        self,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        with self._lock:
            if not self._live_active:
                return super().execute_action(action, args, workspace_id=workspace_id)
            if self._closed:
                raise RuntimeError("visual driver is closed")
            act = str(action or "").strip().lower()
            params = dict(args or {})
            if not act:
                raise ValueError("action is required")
            outcome: dict[str, Any] = {"action": act, "ok": True, "live_cdp": True}

            if act == "navigate":
                url = validate_visual_url(str(params.get("url") or ""), egress_evaluator=self._egress)
                self._send_cdp_raw("Page.navigate", {"url": url})
                self._url = self._eval_js_str("location.href") or url
                self._title = (
                    str(params.get("title")).strip()[:256]
                    if isinstance(params.get("title"), str) and params["title"].strip()
                    else (self._eval_js_str("document.title") or urlsplit(url).hostname or url)
                )
                outcome.update({"url": self._url, "title": self._title})
            elif act in {"click", "double_click", "move"}:
                ref_key, x, y = self._resolve_target(params)
                self._cursor_x = x
                self._cursor_y = y
                self._send_cdp_raw("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
                if act != "move":
                    cnt = 2 if act == "double_click" else 1
                    self._send_cdp_raw(
                        "Input.dispatchMouseEvent",
                        {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": cnt},
                    )
                    self._send_cdp_raw(
                        "Input.dispatchMouseEvent",
                        {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": cnt},
                    )
                if ref_key is not None and ref_key in self._interactive_refs:
                    self._interactive_refs[ref_key]["clicked"] = True
                outcome.update({"ref": ref_key, "x": x, "y": y})
            elif act == "type":
                text = str(params.get("text") or "")
                ref_key, x, y = self._resolve_target(params)
                self._cursor_x = x
                self._cursor_y = y
                self._send_cdp_raw(
                    "Input.dispatchMouseEvent",
                    {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
                )
                self._send_cdp_raw(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
                )
                self._send_cdp_raw("Input.insertText", {"text": text})
                if ref_key is not None and ref_key in self._interactive_refs:
                    self._interactive_refs[ref_key]["value"] = text
                outcome.update({
                    "ref": ref_key,
                    "x": x,
                    "y": y,
                    "typed_len": len(text),
                    "text_scrubbed": scrub_visual_text(text, workspace_id=workspace_id),
                })
            elif act == "keypress":
                key = str(params.get("key") or "").strip()
                if not key:
                    raise ValueError("key is required for keypress")
                self._send_cdp_raw("Input.dispatchKeyEvent", {"type": "keyDown", "key": key[:64]})
                self._send_cdp_raw("Input.dispatchKeyEvent", {"type": "keyUp", "key": key[:64]})
                outcome["key"] = key[:64]
            elif act == "scroll":
                dx = max(-4000, min(int(params.get("dx", 0)), 4000))
                dy = max(-4000, min(int(params.get("dy", 0)), 4000))
                self._send_cdp_raw(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseWheel", "x": self._cursor_x, "y": self._cursor_y, "deltaX": dx, "deltaY": dy},
                )
                self._scroll_x = max(0, self._scroll_x + dx)
                self._scroll_y = max(0, self._scroll_y + dy)
                outcome.update({"scroll_x": self._scroll_x, "scroll_y": self._scroll_y})
            elif act == "set_viewport":
                w = max(320, min(int(params.get("width", self._width)), 4096))
                h = max(240, min(int(params.get("height", self._height)), 4096))
                self._send_cdp_raw(
                    "Emulation.setDeviceMetricsOverride",
                    {"width": w, "height": h, "deviceScaleFactor": 1, "mobile": False},
                )
                self._width = w
                self._height = h
                outcome.update({"width": w, "height": h})
            elif act == "set_cookie":
                name = str(params.get("name") or "").strip()
                value = str(params.get("value") or "")
                if not name:
                    raise ValueError("cookie name is required")
                c_url = self._url if self._url and self._url != "about:blank" else "https://example.invalid"
                self._send_cdp_raw("Network.setCookie", {"name": name[:128], "value": value[:4096], "url": c_url})
                self._cookies[name[:128]] = value[:4096]
                outcome["cookie"] = name[:128]
            elif act in {"clipboard_paste", "set_storage", "wait"}:
                return super().execute_action(action, params, workspace_id=workspace_id)
            else:
                raise ValueError(f"unsupported visual action: {action!r}")

            self._events.append({"action": act, "ts": time.time()})
            if len(self._events) > 256:
                self._events = self._events[-256:]
            frame = self.capture_frame(only_if_changed=False)
            assert frame is not None
            outcome["frame"] = frame.to_dict()
            return outcome

    def execute_cdp(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        meth = str(method or "").strip()
        if not meth:
            raise ValueError("CDP method is required")
        if meth not in ALLOWED_CDP_METHODS or meth in BLOCKED_CDP_METHODS:
            raise PermissionError(f"blocked CDP method: {meth}")
        if not self._live_active:
            return super().execute_cdp(meth, params, workspace_id=workspace_id)
        clean_params = dict(params or {})
        if meth == "Page.navigate":
            clean_params["url"] = validate_visual_url(str(clean_params.get("url") or ""), egress_evaluator=self._egress)
        res = self._send_cdp_raw(meth, clean_params)
        return _scrub_cdp_value(res, workspace_id=workspace_id)

    def export_profile_state(self) -> dict[str, Any]:
        state = super().export_profile_state()
        raw_cookies = {
            str(k): scrub_visual_text(str(v))
            for k, v in (state.get("cookies") or {}).items()
        }
        raw_ls = {
            str(k): scrub_visual_text(str(v))
            for k, v in (state.get("local_storage") or {}).items()
        }
        state["cookies"] = raw_cookies
        state["local_storage"] = raw_ls
        cur_url = str(getattr(self, "_url", "") or "").strip()
        if not self._live_active or not cur_url.startswith(("http://", "https://")):
            return state
        with contextlib.suppress(Exception):
            res = self._send_cdp_raw("Network.getCookies", {"urls": [cur_url]})
            if isinstance(res.get("cookies"), list):
                merged = dict(state.get("cookies") or {})
                for item in res["cookies"]:
                    if isinstance(item, dict) and item.get("name"):
                        merged[str(item["name"])] = scrub_visual_text(str(item.get("value") or ""))
                state["cookies"] = merged
        return state

    def import_profile_state(self, state: dict[str, Any]) -> None:
        super().import_profile_state(state)
        if not self._live_active or not isinstance(state, dict):
            return
        cookies = state.get("cookies")
        if isinstance(cookies, dict) and cookies:
            c_url = str(state.get("last_url") or self._url or "https://example.invalid")
            if c_url == "about:blank":
                c_url = "https://example.invalid"
            cookie_objs = [
                {"name": str(k)[:128], "value": str(v)[:4096], "url": c_url}
                for k, v in cookies.items()
            ]
            with contextlib.suppress(Exception):
                self._send_cdp_raw("Network.setCookies", {"cookies": cookie_objs})


class XvfbDesktopDriver(VirtualViewportDriver):
    """Virtual Xvfb / Wayland sandbox desktop driver with real X11 control & safe virtual fallback."""

    driver_kind = "xvfb_desktop"

    def __init__(
        self,
        *,
        viewport_width: int = 1280,
        viewport_height: int = 800,
        initial_url: str = "about:blank",
        egress_evaluator: EgressPolicyEvaluator | None = None,
        display: str | None = None,
        auto_launch: bool = False,
        cmd_runner: X11CmdRunnerFn | None = None,
    ) -> None:
        super().__init__(
            mode="xvfb_desktop",
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            initial_url=initial_url,
            egress_evaluator=egress_evaluator,
        )
        disp = str(display).strip() if display else _allocate_xvfb_display()
        if _VALID_X11_DISPLAY_RE.fullmatch(disp) is None:
            raise ValueError(f"invalid X11 display: {display!r}")
        self._display = disp
        self._xvfb_binary = shutil.which("Xvfb")
        self._auto_launch = bool(auto_launch)
        self._cmd_runner = cmd_runner
        self._proc: subprocess.Popen[bytes] | None = None
        self._live_active = False

    def _run_x11(self, argv: list[str]) -> tuple[int, bytes, bytes]:
        env = _minimal_subprocess_env(("DISPLAY", self._display))
        if self._cmd_runner is not None:
            return self._cmd_runner(argv, env)
        proc = subprocess.run(argv, env=env, capture_output=True, timeout=10.0, check=False)
        return int(proc.returncode), bytes(proc.stdout or b""), bytes(proc.stderr or b"")

    def start(self) -> None:
        with self._lock:
            super().start()
            if self._cmd_runner is not None:
                self._live_active = True
                return
            if self._auto_launch and self._xvfb_binary:
                self._proc = subprocess.Popen(
                    [
                        self._xvfb_binary,
                        self._display,
                        "-screen",
                        "0",
                        f"{self._width}x{self._height}x24",
                        "-nolisten",
                        "tcp",
                    ],
                    env=_minimal_subprocess_env(("DISPLAY", self._display)),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                self._live_active = True

    def stop(self) -> None:
        with self._lock:
            self._live_active = False
            proc = self._proc
            self._proc = None
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.terminate()
                proc.wait(timeout=3.0)
            if proc.poll() is None:
                with contextlib.suppress(Exception):
                    proc.kill()
        super().stop()

    def capture_frame(self, *, only_if_changed: bool = False) -> VisualFrame | None:
        with self._lock:
            if not self._live_active:
                return super().capture_frame(only_if_changed=only_if_changed)
            code, out, _err = self._run_x11(["import", "-window", "root", "png:-"])
            if code != 0 or not out.startswith(b"\x89PNG"):
                return super().capture_frame(only_if_changed=only_if_changed)
            sig = hashlib.sha256(out).hexdigest()
            changed = sig != self._last_digest
            if only_if_changed and not changed and self._last_frame is not None:
                return None
            self._seq += 1
            frame = VisualFrame(
                seq=self._seq,
                width=self._width,
                height=self._height,
                mime_type="image/png",
                data_b64=base64.b64encode(out).decode("ascii"),
                digest=sig,
                delta_changed=changed,
                url=self._url,
                title=self._title,
                captured_at=time.time(),
            )
            self._last_digest = sig
            self._last_frame = frame
            return frame

    def execute_action(
        self,
        action: str,
        args: dict[str, Any] | None = None,
        *,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        with self._lock:
            if not self._live_active:
                return super().execute_action(action, args, workspace_id=workspace_id)
            if self._closed:
                raise RuntimeError("visual driver is closed")
            act = str(action or "").strip().lower()
            params = dict(args or {})
            if act in {"move", "click", "double_click"}:
                ref_key, x, y = self._resolve_target(params)
                self._cursor_x = x
                self._cursor_y = y
                argv = ["xdotool", "mousemove", str(x), str(y)]
                if act == "click":
                    argv.extend(["click", "1"])
                elif act == "double_click":
                    argv.extend(["click", "--repeat", "2", "1"])
                code, _out, err = self._run_x11(argv)
                if code != 0:
                    raise RuntimeError(f"xdotool {act} failed: {err.decode('utf-8', 'replace')}")
                frame = self.capture_frame(only_if_changed=False)
                assert frame is not None
                return {"action": act, "ok": True, "live_x11": True, "ref": ref_key, "x": x, "y": y, "frame": frame.to_dict()}
            if act == "type":
                text = str(params.get("text") or "")[:4096]
                code, _out, err = self._run_x11(["xdotool", "type", "--clearmodifiers", "--", text])
                if code != 0:
                    raise RuntimeError(f"xdotool type failed: {err.decode('utf-8', 'replace')}")
                frame = self.capture_frame(only_if_changed=False)
                assert frame is not None
                return {
                    "action": act,
                    "ok": True,
                    "live_x11": True,
                    "typed_len": len(text),
                    "text_scrubbed": scrub_visual_text(text, workspace_id=workspace_id),
                    "frame": frame.to_dict(),
                }
            if act == "keypress":
                key = str(params.get("key") or "").strip()
                if not key or key.startswith("-") or _VALID_X11_KEYSYM_RE.fullmatch(key) is None:
                    raise ValueError("invalid X11 key specification")
                code, _out, err = self._run_x11(["xdotool", "key", "--clearmodifiers", "--", key])
                if code != 0:
                    raise RuntimeError(f"xdotool key failed: {err.decode('utf-8', 'replace')}")
                frame = self.capture_frame(only_if_changed=False)
                assert frame is not None
                return {"action": act, "ok": True, "live_x11": True, "key": key[:64], "frame": frame.to_dict()}
            if act == "scroll":
                dy = max(-4000, min(int(params.get("dy", 0)), 4000))
                btn = "5" if dy >= 0 else "4"
                steps = max(1, min(20, abs(dy) // 100 or 1))
                code, _out, err = self._run_x11(["xdotool", "click", "--repeat", str(steps), btn])
                if code != 0:
                    raise RuntimeError(f"xdotool scroll failed: {err.decode('utf-8', 'replace')}")
                self._scroll_y = max(0, self._scroll_y + dy)
                frame = self.capture_frame(only_if_changed=False)
                assert frame is not None
                return {"action": act, "ok": True, "live_x11": True, "scroll_y": self._scroll_y, "frame": frame.to_dict()}
            return super().execute_action(action, params, workspace_id=workspace_id)


def create_visual_driver(
    mode: str = "cdp_browser",
    *,
    viewport_width: int = 1280,
    viewport_height: int = 800,
    initial_url: str = "about:blank",
    backend_mode: str = "auto",
    egress_evaluator: EgressPolicyEvaluator | None = None,
    cdp_ws_url: str | None = None,
    cdp_transport: CdpTransportFn | None = None,
    cmd_runner: X11CmdRunnerFn | None = None,
    auto_launch: bool = False,
    display: str | None = None,
) -> VisualRuntimeDriver:
    """Create the appropriate VisualRuntimeDriver for *mode*."""
    clean_mode = str(mode or "cdp_browser").strip()
    if clean_mode not in VALID_VISUAL_MODES:
        raise ValueError(f"unsupported visual mode: {mode!r}")
    if backend_mode == "virtual":
        return VirtualViewportDriver(
            mode=clean_mode,
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            initial_url=initial_url,
            egress_evaluator=egress_evaluator,
        )
    if clean_mode == "xvfb_desktop":
        return XvfbDesktopDriver(
            viewport_width=viewport_width,
            viewport_height=viewport_height,
            initial_url=initial_url,
            egress_evaluator=egress_evaluator,
            display=display,
            auto_launch=auto_launch,
            cmd_runner=cmd_runner,
        )
    return CDPBrowserDriver(
        viewport_width=viewport_width,
        viewport_height=viewport_height,
        initial_url=initial_url,
        egress_evaluator=egress_evaluator,
        cdp_ws_url=cdp_ws_url,
        cdp_transport=cdp_transport,
        auto_launch=auto_launch,
    )


__all__ = [
    "ALLOWED_CDP_METHODS",
    "BLOCKED_CDP_METHODS",
    "CDPBrowserDriver",
    "CdpTransportFn",
    "VALID_VISUAL_MODES",
    "VirtualViewportDriver",
    "VisualFrame",
    "VisualRuntimeDriver",
    "VisualSnapshot",
    "X11CmdRunnerFn",
    "XvfbDesktopDriver",
    "create_visual_driver",
    "scrub_visual_text",
    "validate_visual_url",
]
