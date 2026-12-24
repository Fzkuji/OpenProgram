"""Paired devices: one-time pairing codes and long-lived device credentials.

The owner token (``owner_auth.OwnerAuthState``) is new on every Web start,
which suits this computer's own clients: the App and the CLI read it from
the state directory. Another device cannot, so it pairs once instead:

* An authenticated client asks for a **pairing code** (``POST
  /api/auth/pairings``). It is single-use, lives ten minutes and only in
  this process, and travels in a link fragment (``/#pair=<code>``) or a QR
  code of that link.
* The other device redeems it (``POST /api/auth/pair``) for a **device
  credential** ``opd1.<id>.<secret>``. A browser receives it as an HttpOnly
  cookie, a native client in the response body for ``Authorization:
  Bearer``. Only ``sha256(secret)`` is stored, in ``<state>/web/devices.json``.
* Before a native client sends its credential it can have the server prove
  that it is the one that issued it (:meth:`DeviceRegistry.prove`): both
  ends hold ``sha256(secret)``, and the server answers the client's nonce
  with an HMAC under it. The proof also says whether the device is still
  paired, so the server keeps the hashes of devices that no longer are.
* The credential survives Web restarts. A device unused for thirty days is
  forgotten; the owner revokes one at any time, which also closes its open
  WebSockets.

A device acts as the same single owner as every other client: pairing
grants the owner's authority, and the device id is recorded only to list,
audit and revoke it. Design: docs/reference/design/ui/remote-web-access.html.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from openprogram.host.security.backend_endpoint import create_device_challenge_proof

_CLUSTER_PAIRINGS_NS = "cluster_device_pairings"


def _multi_worker_sync_enabled() -> bool:
    if os.environ.get("OPENPROGRAM_MULTI_WORKER", "").strip().lower() in {"1", "true", "yes", "on"}:
        return True
    try:
        from openprogram.state.backend_adapter import distributed_coordination_enabled

        return distributed_coordination_enabled()
    except Exception:
        _log.debug("distributed coordination check failed; assuming single-worker", exc_info=True)
        return False

_log = logging.getLogger(__name__)

PAIRING_TTL_SECONDS = 10 * 60
IDLE_LIMIT_SECONDS = 30 * 24 * 60 * 60
# last_used is written to disk at most this often per device, so an active
# phone does not rewrite the file on every request.
_TOUCH_INTERVAL_SECONDS = 60 * 60
_MAX_PENDING_PAIRINGS = 16
_MAX_LABEL = 64
# How many devices that are no longer paired can still be told so.
_MAX_FORMER = 64

DEVICE_TOKEN_PREFIX = "opd1."
_DEVICE_TOKEN_RE = re.compile(r"^opd1\.([0-9a-f]{16})\.([A-Za-z0-9_-]{43})$")
_PAIRING_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
_DEVICE_ID_RE = re.compile(r"^[0-9a-f]{16}$")
_SECRET_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def clean_label(value: object) -> str:
    """A display label: one line, at most 64 characters, never empty."""
    text = _CONTROL_RE.sub(" ", str(value or "")).strip()
    text = re.sub(r"\s+", " ", text)[:_MAX_LABEL].strip()
    return text or "Device"


def label_from_user_agent(user_agent: str | None) -> str:
    """``Safari on iPhone``-style label for a browser that paired itself."""
    ua = user_agent or ""
    if "iPhone" in ua:
        system = "iPhone"
    elif "iPad" in ua:
        system = "iPad"
    elif "Android" in ua:
        system = "Android"
    elif "Mac OS X" in ua or "Macintosh" in ua:
        system = "Mac"
    elif "Windows" in ua:
        system = "Windows"
    elif "Linux" in ua or "X11" in ua:
        system = "Linux"
    else:
        system = ""
    if "Edg/" in ua:
        browser = "Edge"
    elif "Firefox/" in ua or "FxiOS" in ua:
        browser = "Firefox"
    elif "Chrome/" in ua or "CriOS" in ua:
        browser = "Chrome"
    elif "Safari/" in ua:
        browser = "Safari"
    else:
        browser = ""
    if browser and system:
        return f"{browser} on {system}"
    return browser or system or "Device"


@dataclass
class Device:
    id: str
    label: str
    created_at: float
    last_used_at: float
    secret_hash: str

    def public(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
        }


@dataclass
class _Pairing:
    label: str | None
    expires_at: float
    cluster_backed: bool = False


class DeviceRegistry:
    """Paired devices of one profile, persisted when ``path`` is given."""

    def __init__(self, path: Path | None = None, *, clock: Callable[[], float] = time.time):
        self._path = Path(path) if path is not None else None
        self._clock = clock
        self._lock = threading.Lock()
        self._devices: dict[str, Device] = {}
        self._pairings: dict[str, _Pairing] = {}
        self._watchers: dict[str, set[Callable[[], None]]] = {}
        self._persisted_use: dict[str, float] = {}
        # Revoked and expired devices, the latest last: id to secret_hash.
        self._former: dict[str, str] = {}
        self._loaded_stat: tuple[int, int] | None = None
        self._load()

    # ── storage ──────────────────────────────────────────────────────────
    @staticmethod
    def _notify_watchers(watchers: list[tuple[str, Callable[[], None]]]) -> None:
        for device_id, notify in watchers:
            try:
                notify()
            except Exception:
                _log.warning("a connection of revoked device %s was not closed", device_id, exc_info=True)

    @contextlib.contextmanager
    def _file_lock(self) -> Iterator[None]:
        if self._path is None:
            yield
            return
        from openprogram.state.files.private import _private_file_lock

        with _private_file_lock(self._path, root=self._path.parent, timeout=10.0):
            yield

    def _reload_if_changed_locked(self) -> list[tuple[str, Callable[[], None]]]:
        if self._path is None:
            return []
        try:
            st = self._path.stat()
            sig = (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            if self._loaded_stat is None:
                return []
            self._loaded_stat = None
            removed_ids = list(self._devices)
            self._devices.clear()
            self._persisted_use.clear()
            self._former.clear()
            return [
                (rid, notify)
                for rid in removed_ids
                for notify in self._watchers.pop(rid, ())
            ]
        except OSError:
            return []
        if self._loaded_stat == sig:
            return []
        return self._load()

    def _load(self) -> list[tuple[str, Callable[[], None]]]:
        if self._path is None:
            return []
        try:
            st = self._path.stat()
            sig = (st.st_mtime_ns, st.st_size)
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            _log.warning("failed to read device registry at %s; keeping in-memory state", self._path, exc_info=True)
            return []
        self._loaded_stat = sig
        if not isinstance(payload, dict) or payload.get("version") != 1:
            return []
        entries = payload.get("devices")
        if not isinstance(entries, list):
            return []
        loaded_devices: dict[str, Device] = {}
        loaded_use: dict[str, float] = {}
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            try:
                raw_created = entry["created_at"]
                raw_last_used = entry["last_used_at"]
                if isinstance(raw_created, bool) or isinstance(raw_last_used, bool):
                    continue
                created_at = float(raw_created)
                last_used_at = float(raw_last_used)
                if not (math.isfinite(created_at) and math.isfinite(last_used_at)):
                    continue
                device = Device(
                    id=str(entry["id"]),
                    label=clean_label(entry["label"]),
                    created_at=created_at,
                    last_used_at=last_used_at,
                    secret_hash=str(entry["secret_hash"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if _DEVICE_ID_RE.match(device.id) and _SECRET_HASH_RE.match(device.secret_hash):
                loaded_devices[device.id] = device
                loaded_use[device.id] = device.last_used_at
        prev_ids = set(self._devices)
        self._devices = loaded_devices
        self._persisted_use = loaded_use
        former = payload.get("former")
        self._former = {
            str(device_id): str(secret_hash)
            for device_id, secret_hash in (former.items() if isinstance(former, dict) else ())
            if _DEVICE_ID_RE.match(str(device_id)) and _SECRET_HASH_RE.match(str(secret_hash))
        }
        removed_ids = prev_ids - set(loaded_devices)
        return [
            (rid, notify)
            for rid in removed_ids
            for notify in self._watchers.pop(rid, ())
        ]

    def _save(self) -> None:
        """Write the device list atomically, readable by this user only."""
        if self._path is None:
            return
        content = json.dumps(
            {
                "version": 1,
                "devices": [
                    {
                        "id": d.id,
                        "label": d.label,
                        "created_at": d.created_at,
                        "last_used_at": d.last_used_at,
                        "secret_hash": d.secret_hash,
                    }
                    for d in sorted(self._devices.values(), key=lambda d: d.created_at)
                ],
                # In the order they were dropped: the oldest go first.
                "former": self._former,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        from openprogram.host._platform.filesystem import restrict_to_user
        from openprogram.state.files.private import _private_atomic_write

        _private_atomic_write(
            self._path,
            lambda handle: handle.write(content),
            root=self._path.parent,
        )
        restrict_to_user(self._path)
        self._persisted_use = {d.id: d.last_used_at for d in self._devices.values()}
        try:
            st = self._path.stat()
            self._loaded_stat = (st.st_mtime_ns, st.st_size)
        except OSError:
            self._loaded_stat = None

    # ── expiry ───────────────────────────────────────────────────────────
    def _expire(self, now: float) -> tuple[bool, list[tuple[str, Callable[[], None]]]]:
        """Drop stale pairings and idle devices; return (devices_changed, dropped_watchers)."""
        for code_hash in [k for k, p in self._pairings.items() if p.expires_at <= now]:
            del self._pairings[code_hash]
        idle = [d.id for d in self._devices.values() if now - d.last_used_at > IDLE_LIMIT_SECONDS]
        watchers: list[tuple[str, Callable[[], None]]] = []
        for device_id in idle:
            self._drop(device_id)
            for notify in self._watchers.pop(device_id, ()):
                watchers.append((device_id, notify))
        return bool(idle), watchers

    def _drop(self, device_id: str) -> bool:
        device = self._devices.pop(device_id, None)
        if device is None:
            return False
        self._persisted_use.pop(device_id, None)
        self._former[device_id] = device.secret_hash
        while len(self._former) > _MAX_FORMER:
            del self._former[next(iter(self._former))]
        return True

    # ── pairing ──────────────────────────────────────────────────────────
    def create_pairing(self, label: str | None = None) -> tuple[str, float]:
        """Mint a single-use code; return it with its expiry time."""
        code = _b64(secrets.token_bytes(32))
        now = self._clock()
        clean_lbl = clean_label(label) if label else None
        code_hash = _digest(code)
        expires_at = now + PAIRING_TTL_SECONDS
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock, self._file_lock():
            watchers_to_notify.extend(self._reload_if_changed_locked())
            changed, expired_watchers = self._expire(now)
            watchers_to_notify.extend(expired_watchers)
            if changed:
                self._save()
            evicted_oldest: str | None = None
            if len(self._pairings) >= _MAX_PENDING_PAIRINGS:
                evicted_oldest = min(self._pairings, key=lambda k: self._pairings[k].expires_at)
                del self._pairings[evicted_oldest]
            cluster_backed = False
            if _multi_worker_sync_enabled():
                try:
                    from openprogram.state.backend_adapter import get_state_backend_adapter

                    adapter = get_state_backend_adapter()
                    if evicted_oldest is not None:
                        adapter.delete(_CLUSTER_PAIRINGS_NS, evicted_oldest)
                    raw = json.dumps({"label": clean_lbl, "expires_at": expires_at}).encode("utf-8")
                    adapter.set(_CLUSTER_PAIRINGS_NS, code_hash, raw, ttl_s=PAIRING_TTL_SECONDS)
                    cluster_backed = True
                except Exception:
                    _log.warning("cluster pairing store failed; keeping local pairing code only", exc_info=True)
            self._pairings[code_hash] = _Pairing(
                label=clean_lbl,
                expires_at=expires_at,
                cluster_backed=cluster_backed,
            )
        self._notify_watchers(watchers_to_notify)
        return code, expires_at

    def redeem(self, code: str, *, label_hint: str | None = None) -> tuple[Device, str] | None:
        """Spend a pairing code; return the new device and its credential."""
        if not isinstance(code, str):
            return None
        code = code.strip()
        if not _PAIRING_CODE_RE.match(code):
            return None
        now = self._clock()
        code_hash = _digest(code)
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock, self._file_lock():
            watchers_to_notify.extend(self._reload_if_changed_locked())
            changed, expired_watchers = self._expire(now)
            watchers_to_notify.extend(expired_watchers)
            pairing = self._pairings.pop(code_hash, None)
            if _multi_worker_sync_enabled():
                cluster_pairing: _Pairing | None = None
                cluster_checked = False
                try:
                    from openprogram.state.backend_adapter import get_state_backend_adapter

                    adapter = get_state_backend_adapter()
                    raw = adapter.get(_CLUSTER_PAIRINGS_NS, code_hash)
                    cluster_checked = True
                    if raw is not None and adapter.delete(_CLUSTER_PAIRINGS_NS, code_hash):
                        data = json.loads(raw.decode("utf-8"))
                        raw_exp = data.get("expires_at") if isinstance(data, dict) else None
                        if (
                            isinstance(data, dict)
                            and not isinstance(raw_exp, bool)
                            and isinstance(raw_exp, (int, float))
                            and math.isfinite(float(raw_exp))
                            and float(raw_exp) > now
                        ):
                            cluster_pairing = _Pairing(
                                label=data.get("label") if isinstance(data.get("label"), str) else None,
                                expires_at=float(raw_exp),
                                cluster_backed=True,
                            )
                except Exception:
                    _log.warning("cluster pairing lookup failed", exc_info=True)
                if cluster_checked and (pairing is None or pairing.cluster_backed):
                    pairing = cluster_pairing
            if pairing is None:
                if changed:
                    self._save()
                result = None
            else:
                device_id = secrets.token_hex(8)
                while device_id in self._devices or device_id in self._former:
                    device_id = secrets.token_hex(8)
                secret = _b64(secrets.token_bytes(32))
                device = Device(
                    id=device_id,
                    label=pairing.label or clean_label(label_hint),
                    created_at=now,
                    last_used_at=now,
                    secret_hash=_digest(secret),
                )
                self._devices[device_id] = device
                self._save()
                result = (device, f"{DEVICE_TOKEN_PREFIX}{device_id}.{secret}")
        self._notify_watchers(watchers_to_notify)
        return result

    # ── verification ─────────────────────────────────────────────────────
    def verify(self, token: str | None) -> str | None:
        """The device id a credential names, when it is live; else None."""
        if not token or not token.startswith(DEVICE_TOKEN_PREFIX):
            return None
        match = _DEVICE_TOKEN_RE.match(token)
        if match is None:
            return None
        device_id, secret = match.groups()
        now = self._clock()
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        result: str | None = None
        with self._lock:
            watchers_to_notify.extend(self._reload_if_changed_locked())
            device = self._devices.get(device_id)
            needs_expire = any(now - d.last_used_at > IDLE_LIMIT_SECONDS for d in self._devices.values())
            valid = device is not None and hmac.compare_digest(device.secret_hash, _digest(secret))
            needs_touch = valid and (now - self._persisted_use.get(device_id, 0.0) >= _TOUCH_INTERVAL_SECONDS)
            if needs_expire or needs_touch:
                with self._file_lock():
                    watchers_to_notify.extend(self._reload_if_changed_locked())
                    changed, expired_watchers = self._expire(now)
                    watchers_to_notify.extend(expired_watchers)
                    device = self._devices.get(device_id)
                    valid = device is not None and hmac.compare_digest(device.secret_hash, _digest(secret))
                    if not valid:
                        if changed:
                            self._save()
                    else:
                        assert device is not None
                        device.last_used_at = now
                        if changed or now - self._persisted_use.get(device_id, 0.0) >= _TOUCH_INTERVAL_SECONDS:
                            self._save()
                        result = device_id
            elif valid:
                assert device is not None
                device.last_used_at = now
                result = device_id
        self._notify_watchers(watchers_to_notify)
        return result

    def prove(self, device_id: str, nonce: str) -> tuple[str, str] | None:
        """Prove to a device that this server issued its credential.

        Returns the device's state, ``paired`` or ``revoked``, and the proof
        over the nonce and that state; None for a device never paired here.
        Asking is no use of the credential: it does not postpone its expiry.
        """
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock:
            watchers_to_notify.extend(self._reload_if_changed_locked())
            device = self._devices.get(device_id)
            if device is None:
                state, secret_hash = "revoked", self._former.get(device_id)
            else:
                idle = self._clock() - device.last_used_at > IDLE_LIMIT_SECONDS
                state, secret_hash = "revoked" if idle else "paired", device.secret_hash
        self._notify_watchers(watchers_to_notify)
        if secret_hash is None:
            return None
        return state, create_device_challenge_proof(secret_hash=secret_hash, nonce=nonce, state=state)

    # ── management ───────────────────────────────────────────────────────
    def list(self) -> list[dict]:
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock:
            watchers_to_notify.extend(self._reload_if_changed_locked())
            if any(self._clock() - d.last_used_at > IDLE_LIMIT_SECONDS for d in self._devices.values()):
                with self._file_lock():
                    watchers_to_notify.extend(self._reload_if_changed_locked())
                    changed, expired_watchers = self._expire(self._clock())
                    watchers_to_notify.extend(expired_watchers)
                    if changed:
                        self._save()
            devices = sorted(self._devices.values(), key=lambda d: d.created_at)
            listing = [d.public() for d in devices]
        self._notify_watchers(watchers_to_notify)
        return listing

    def rename(self, device_id: str, label: str) -> bool:
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock, self._file_lock():
            watchers_to_notify.extend(self._reload_if_changed_locked())
            changed, expired_watchers = self._expire(self._clock())
            watchers_to_notify.extend(expired_watchers)
            device = self._devices.get(device_id)
            if device is None:
                if changed:
                    self._save()
                renamed = False
            else:
                device.label = clean_label(label)
                self._save()
                renamed = True
        self._notify_watchers(watchers_to_notify)
        return renamed

    def revoke(self, device_id: str) -> bool:
        """Forget a device and close its live connections."""
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock, self._file_lock():
            watchers_to_notify.extend(self._reload_if_changed_locked())
            changed, expired_watchers = self._expire(self._clock())
            watchers_to_notify.extend(expired_watchers)
            popped = self._drop(device_id)
            if popped:
                for notify in self._watchers.pop(device_id, ()):
                    watchers_to_notify.append((device_id, notify))
            if popped or changed:
                self._save()
        self._notify_watchers(watchers_to_notify)
        return popped

    def watch(self, device_id: str, notify: Callable[[], None]) -> Callable[[], None]:
        """Call ``notify`` once if ``device_id`` is revoked; return an unwatch."""
        stale = False
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock:
            watchers_to_notify.extend(self._reload_if_changed_locked())
            device = self._devices.get(device_id)
            if device is None or self._clock() - device.last_used_at > IDLE_LIMIT_SECONDS:
                stale = True
            else:
                self._watchers.setdefault(device_id, set()).add(notify)
        self._notify_watchers(watchers_to_notify)
        if stale:
            self._notify_watchers([(device_id, notify)])

        def unwatch() -> None:
            with self._lock:
                watchers = self._watchers.get(device_id)
                if watchers is not None:
                    watchers.discard(notify)
                    if not watchers:
                        self._watchers.pop(device_id, None)

        return unwatch


__all__ = [
    "DEVICE_TOKEN_PREFIX",
    "Device",
    "DeviceRegistry",
    "IDLE_LIMIT_SECONDS",
    "PAIRING_TTL_SECONDS",
    "clean_label",
    "label_from_user_agent",
]
