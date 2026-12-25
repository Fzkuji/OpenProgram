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
  WebSockets. The codes it asked for and nobody has used yet end with it.
* A device may say which one it is (:meth:`DeviceRegistry.identify`): the
  permanent id of a computer or of the phone app, kept as ``member``. It is a
  statement, not a proof, so it never ends or replaces another entry.
* A device may prove its own key (:meth:`DeviceRegistry.bind_key`,
  ``host/my_devices``). By that key it is known in the list of the owner's
  devices, and one in the list gets an entry without a code
  (:meth:`DeviceRegistry.add_row`, ``device_doors``).

:func:`rights_of` alone says what a device may do. Today each acts as the
same single owner as every other client, and the device id is recorded only
to list, audit and revoke it.
Design: docs/reference/design/ui/remote-web-access.html.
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
from typing import Any, Callable, Collection, Iterator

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
#: The permanent id a computer or the phone app says of itself.
MEMBER_RE = re.compile(r"^[0-9a-f]{32}$")
#: The form of a device's own key (``host/my_devices/key.py``, which checks it when it is proved).
_KEY_RE = re.compile(r"[A-Za-z0-9_-]{43}")
_KINDS = ("computer", "phone", "browser")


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


def _optional_fields(entry: dict) -> dict[str, Any]:
    """What an entry or a stored code may say beside its required fields; a malformed one is left out."""
    fields: dict[str, Any] = {}
    if entry.get("kind") in _KINDS:
        fields["kind"] = entry["kind"]
    if isinstance(member := entry.get("member"), str) and MEMBER_RE.fullmatch(member):
        fields["member"] = member
    if isinstance(profile := entry.get("profile"), str) and profile:
        fields["profile"] = profile[:_MAX_LABEL]
    if isinstance(machine := entry.get("machine"), str) and machine:
        fields["machine"] = machine[:_MAX_LABEL]
    if isinstance(entry.get("mine"), bool):
        fields["mine"] = entry["mine"]
    if isinstance(maker := entry.get("maker"), str) and _DEVICE_ID_RE.fullmatch(maker):
        fields["maker"] = maker
    if isinstance(key := entry.get("key"), str) and _KEY_RE.fullmatch(key):
        fields["key"] = key
    if entry.get("joined") is True:
        fields["joined"] = True
    return fields


@dataclass
class Device:
    id: str
    label: str
    created_at: float
    last_used_at: float
    secret_hash: str
    kind: str = ""
    # The permanent id the device said, "" until it does.
    member: str = ""
    # A computer's profile, "" the usual one. Two profiles have one id when the data folder of one was made from
    # the other's; they are two devices.
    profile: str = ""
    # The hardware id a computer said, which stays when its data is lost.
    machine: str = ""
    # Whether the owner counts it among their own devices; None when never asked.
    mine: bool | None = None
    # The device whose code it paired with; None for a code asked for at this computer. What a device let in ends
    # with it (``revoke``).
    maker: str | None = None
    # The device's own key once it has proved it, "" until then.
    key: str = ""
    # It got this entry for being in the list (``add_row``) and has not signed in with it yet.
    joined: bool = False

    def public(self) -> dict:
        return {
            "id": self.id,
            "label": self.label,
            "created_at": self.created_at,
            "last_used_at": self.last_used_at,
            "kind": self.kind,
            "member": self.member,
            "profile": self.profile,
            "mine": self.mine,
        }

    def row(self) -> dict:
        return {**self.public(), "maker": self.maker, "key": self.key, "machine": self.machine}


def rights_of(row: dict | None, owner: dict) -> dict | None:
    """The authority a pairing gives here, None for none: the only place where a pairing becomes rights.

    ``row`` is the device's entry (``DeviceRegistry.row``) and ``owner`` the owner's authority. Every entry has
    all of it."""
    return None if row is None else owner


@dataclass
class _Pairing:
    label: str | None
    expires_at: float
    cluster_backed: bool = False
    # The paired device that asked for the code; None for the owner at this computer.
    maker: str | None = None
    mine: bool | None = None
    member: str = ""
    kind: str = ""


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
        # Codes used in the last ten minutes: hash to the device each made and the time it is forgotten.
        self._used_codes: dict[str, tuple[str, float]] = {}
        self._lasting: Callable[[str], bool] = lambda _member: False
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
                    **_optional_fields(entry),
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
                        **_optional_fields(vars(d)),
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
        for code_hash in [k for k, (_, until) in self._used_codes.items() if until <= now]:
            del self._used_codes[code_hash]
        idle = self._idle(now)
        watchers: list[tuple[str, Callable[[], None]]] = []
        for device_id in idle:
            self._drop(device_id)
            for notify in self._watchers.pop(device_id, ()):
                watchers.append((device_id, notify))
        return bool(idle), watchers

    def _idle(self, now: float) -> list[str]:
        """The devices unused for too long. Of a computer that lasts (``set_lasting``) the entry used last is not one."""
        idle = []
        for device in self._devices.values():
            if now - device.last_used_at <= IDLE_LIMIT_SECONDS:
                continue
            if device.kind == "computer" and device.key and self._lasting(device.key):
                rows = [d for d in self._devices.values() if d.key == device.key]
                if device is max(rows, key=lambda d: (d.last_used_at, d.created_at)):
                    continue
            idle.append(device.id)
        return idle

    def set_lasting(self, predicate: Callable[[str], bool]) -> None:
        """Say which computers, by their own key, are never forgotten for being unused.

        It is asked while the registry is locked, so it must not use the registry."""
        self._lasting = predicate

    def _add(self, **fields: Any) -> tuple[Device, str]:
        """A new entry and its credential."""
        now = self._clock()
        device_id = secrets.token_hex(8)
        while device_id in self._devices or device_id in self._former:
            device_id = secrets.token_hex(8)
        secret = _b64(secrets.token_bytes(32))
        device = Device(id=device_id, created_at=now, last_used_at=now, secret_hash=_digest(secret), **fields)
        self._devices[device_id] = device
        self._save()
        return device, f"{DEVICE_TOKEN_PREFIX}{device_id}.{secret}"

    def _drop(self, device_id: str, heir: str = "") -> bool:
        """Forget an entry. What was paired with its codes counts as let in by ``heir``, the same device's newer one."""
        device = self._devices.pop(device_id, None)
        if device is None:
            return False
        for made in self._devices.values():
            if heir and made.maker == device_id:
                made.maker = heir
        self._persisted_use.pop(device_id, None)
        self._former[device_id] = device.secret_hash
        while len(self._former) > _MAX_FORMER:
            del self._former[next(iter(self._former))]
        self._drop_codes_of(device_id)
        return True

    def _drop_codes_of(self, device_id: str) -> None:
        """End the codes a device asked for and nobody has used."""
        for code_hash in [k for k, p in self._pairings.items() if p.maker == device_id]:
            del self._pairings[code_hash]
        if not _multi_worker_sync_enabled():
            return
        try:
            from openprogram.state.backend_adapter import get_state_backend_adapter

            adapter = get_state_backend_adapter()
            for code_hash in adapter.list_prefix(_CLUSTER_PAIRINGS_NS):
                raw = adapter.get(_CLUSTER_PAIRINGS_NS, code_hash)
                data = json.loads(raw.decode("utf-8")) if raw is not None else None
                if isinstance(data, dict) and data.get("maker") == device_id:
                    adapter.delete(_CLUSTER_PAIRINGS_NS, code_hash)
        except Exception:
            # ``_take_pairing`` still refuses a code whose device is gone.
            _log.warning("the pairing codes of a dropped device were not deleted from the cluster", exc_info=True)

    # ── pairing ──────────────────────────────────────────────────────────
    def create_pairing(
        self,
        label: str | None = None,
        *,
        maker: str | None = None,
        mine: bool | None = None,
        member: str = "",
        kind: str = "",
    ) -> tuple[str, float]:
        """Mint a single-use code; return it with its expiry time.

        ``maker`` is the paired device that asks for it; the code ends with it.
        ``mine``, ``member`` and ``kind`` go to the device that pairs with the code, ``mine`` only as far as the
        maker has it (``_mine_from``)."""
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
                    raw = json.dumps({"label": clean_lbl, "expires_at": expires_at, "maker": maker, "mine": mine,
                                      "member": member, "kind": kind}).encode("utf-8")
                    adapter.set(_CLUSTER_PAIRINGS_NS, code_hash, raw, ttl_s=PAIRING_TTL_SECONDS)
                    cluster_backed = True
                except Exception:
                    _log.warning("cluster pairing store failed; keeping local pairing code only", exc_info=True)
            self._pairings[code_hash] = _Pairing(
                label=clean_lbl,
                expires_at=expires_at,
                cluster_backed=cluster_backed,
                maker=maker,
                mine=mine,
                member=member,
                kind=kind,
            )
        self._notify_watchers(watchers_to_notify)
        return code, expires_at

    @staticmethod
    def _code_hash(code: object) -> str | None:
        if not isinstance(code, str):
            return None
        code = code.strip()
        return _digest(code) if _PAIRING_CODE_RE.match(code) else None

    def _take_pairing(self, code_hash: str, now: float) -> _Pairing | None:
        """Remove a pending code and return it, unless it is no longer good."""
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
                            **_optional_fields(data),
                        )
            except Exception:
                _log.warning("cluster pairing lookup failed", exc_info=True)
            if cluster_checked and (pairing is None or pairing.cluster_backed):
                pairing = cluster_pairing
        if pairing is not None and pairing.maker is not None and pairing.maker not in self._devices:
            return None
        return pairing

    def _mine_from(self, pairing: _Pairing) -> bool | None:
        """``mine`` of a device that pairs with a code: never more than the device that asked for the code has now.

        One that is only this computer's lets in no other; of a browser, and of one never asked about, the owner is
        asked afterwards."""
        maker = self._devices.get(pairing.maker or "")
        if maker is None:
            return pairing.mine
        mine = self._mine_of(maker)
        if mine and maker.kind != "browser":
            return pairing.mine
        return False if False in (mine, pairing.mine) else None

    def _mine_of(self, device: Device) -> bool | None:
        """``mine`` of an entry; None again, so the owner is asked, once the device that let it in is gone."""
        return None if device.mine and device.maker and device.maker not in self._devices else device.mine

    def spend(self, code: str) -> bool:
        """Use up a pairing code without pairing: the device that opened it is paired already."""
        code_hash = self._code_hash(code)
        if code_hash is None:
            return False
        now = self._clock()
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock, self._file_lock():
            watchers_to_notify.extend(self._reload_if_changed_locked())
            changed, expired_watchers = self._expire(now)
            watchers_to_notify.extend(expired_watchers)
            spent = self._take_pairing(code_hash, now) is not None
            if changed:
                self._save()
        self._notify_watchers(watchers_to_notify)
        return spent

    def redeem(self, code: str, *, label_hint: str | None = None, browser: bool = False) -> tuple[Device, str] | None:
        """Spend a pairing code; return the new device and its credential.

        A ``browser`` is one whatever the code was meant for, and has no permanent id."""
        code_hash = self._code_hash(code)
        if code_hash is None:
            return None
        now = self._clock()
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock, self._file_lock():
            watchers_to_notify.extend(self._reload_if_changed_locked())
            changed, expired_watchers = self._expire(now)
            watchers_to_notify.extend(expired_watchers)
            pairing = self._take_pairing(code_hash, now)
            if pairing is None:
                if changed:
                    self._save()
                result = None
            else:
                result = self._add(
                    label=pairing.label or clean_label(label_hint),
                    kind="browser" if browser else pairing.kind,
                    member="" if browser else pairing.member,
                    mine=self._mine_from(pairing),
                    maker=pairing.maker,
                )
                self._used_codes[code_hash] = (result[0].id, now + PAIRING_TTL_SECONDS)
        self._notify_watchers(watchers_to_notify)
        return result

    # ── verification ─────────────────────────────────────────────────────
    def verify(self, token: str | None, *, browser: bool = False) -> str | None:
        """The device id a credential names, when it is live; else None.

        ``browser``: it came as the cookie only a browser holds, which an entry of an earlier version does
        not say yet."""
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
            needs_expire = bool(self._idle(now))
            valid = device is not None and hmac.compare_digest(device.secret_hash, _digest(secret))
            needs_touch = valid and (now - self._persisted_use.get(device_id, 0.0) >= _TOUCH_INTERVAL_SECONDS
                                     or (browser and not device.kind) or device.joined)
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
                        if browser and not device.kind:
                            device.kind, changed = "browser", True
                        if device.joined:
                            # The device has its new credential: those it had before end.
                            device.joined, changed = False, True
                            ids = list(self._devices)
                            for old in ids[:ids.index(device_id)]:
                                if self._devices[old].key != device.key:
                                    continue
                                self._drop(old, heir=device_id)
                                watchers_to_notify.extend((old, notify) for notify in self._watchers.pop(old, ()))
                        if changed or now - self._persisted_use.get(device_id, 0.0) >= _TOUCH_INTERVAL_SECONDS:
                            self._save()
                        result = device_id
            elif valid:
                assert device is not None
                device.last_used_at = now
                result = device_id
        self._notify_watchers(watchers_to_notify)
        return result

    def prove(self, device_id: str, nonce: str, at: str = "") -> tuple[str, str] | None:
        """Prove to a device that this server issued its credential.

        Returns the device's state, ``paired`` or ``revoked``, and the proof
        over the nonce, that state and ``at``, the address it was asked at if
        the device named one; None for a device never paired here.
        Asking is no use of the credential: it does not postpone its expiry.
        """
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock:
            watchers_to_notify.extend(self._reload_if_changed_locked())
            device = self._devices.get(device_id)
            if device is None:
                state, secret_hash = "revoked", self._former.get(device_id)
            else:
                idle = device_id in self._idle(self._clock())
                state, secret_hash = "revoked" if idle else "paired", device.secret_hash
        self._notify_watchers(watchers_to_notify)
        if secret_hash is None:
            return None
        return state, create_device_challenge_proof(secret_hash=secret_hash, nonce=nonce, state=state, at=at)

    # ── management ───────────────────────────────────────────────────────
    def list(self) -> list[dict]:
        return self._rows(Device.public)

    def rows_of(self, member: str) -> list[dict]:
        """The entries whose device said the permanent id ``member``."""
        return [row for row in self._rows(Device.row) if member and row["member"] == member]

    def rows_of_key(self, key: str) -> list[dict]:
        """The entries whose device proved the key ``key``."""
        return [row for row in self._rows(Device.row) if key and row["key"] == key]

    def row(self, device_id: str) -> dict | None:
        return next((row for row in self._rows(Device.row) if row["id"] == device_id), None)

    def _rows(self, view: Callable[[Device], dict]) -> list[dict]:
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock:
            watchers_to_notify.extend(self._reload_if_changed_locked())
            if self._idle(self._clock()):
                with self._file_lock():
                    watchers_to_notify.extend(self._reload_if_changed_locked())
                    changed, expired_watchers = self._expire(self._clock())
                    watchers_to_notify.extend(expired_watchers)
                    if changed:
                        self._save()
            devices = sorted(self._devices.values(), key=lambda d: d.created_at)
            listing = [{**view(d), "mine": self._mine_of(d)} for d in devices]
        self._notify_watchers(watchers_to_notify)
        return listing

    def rename(self, device_id: str, label: str) -> bool:
        def change(device: Device) -> bool:
            device.label = clean_label(label)
            return True

        return self._change(device_id, change)

    def set_mine(self, device_id: str, mine: bool) -> bool:
        """Record whether the owner counts this device among their own."""
        def change(device: Device) -> bool:
            device.mine = mine
            if device.maker not in self._devices:
                device.maker = None    # From now on it is here by the owner's word.
            return True

        return self._change(device_id, change)

    def identify(self, device_id: str, member: str, kind: str, *, profile: str = "", name: str = "",
                 machine: str = "") -> str:
        """Keep the permanent id a paired device says of itself: ``new``, ``same`` or ``different``.

        It is written once. An entry that has another id or profile keeps it: a data folder was copied to a
        second computer or profile. A browser has none, and nobody else's entry is touched. An older version
        labelled each profile with the computer's name alone; that label becomes ``name``, one a person typed
        stays. ``machine`` is a computer's hardware id."""
        outcome = "different"
        profile = profile.lower()[:_MAX_LABEL]

        def change(device: Device) -> bool:
            nonlocal outcome
            if device.kind == "browser" or (device.member and (device.member, device.profile) != (member, profile)):
                return False
            outcome = "same" if device.member else "new"
            if outcome == "new":
                device.member, device.kind, device.profile = member, kind, profile
                if profile and device.label == clean_label(f"OpenProgram on {name.rpartition(' (')[0]}"):
                    device.label = clean_label(f"OpenProgram on {name}")
            before, device.machine = device.machine, machine[:_MAX_LABEL] or device.machine
            return outcome == "new" or device.machine != before

        self._change(device_id, change)
        return outcome

    def bind_key(self, device_id: str, key: str) -> str:
        """Keep the key a paired device has proved to be its own: ``new``, ``same`` or ``different``.

        It is written once; a device with another key pairs again. A browser has none."""
        outcome = "different"

        def change(device: Device) -> bool:
            nonlocal outcome
            if device.kind == "browser" or not _KEY_RE.fullmatch(key) or device.key not in ("", key):
                return False
            outcome, device.key = "same" if device.key else "new", key
            return outcome == "new"

        self._change(device_id, change)
        return outcome

    def add_row(self, key: str, member: str, kind: str, label: str, *, profile: str = "") -> tuple[Device, str]:
        """An entry and its credential for a device in the list that has proved its key.

        Its earlier entries end once it signs in with this one."""
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock, self._file_lock():
            watchers_to_notify.extend(self._reload_if_changed_locked())
            watchers_to_notify.extend(self._expire(self._clock())[1])
            added = self._add(label=clean_label(label), mine=True, joined=True,
                              **_optional_fields({"key": key, "member": member, "kind": kind,
                                                  "profile": profile.lower()}))
        self._notify_watchers(watchers_to_notify)
        return added

    def _change(self, device_id: str, change: Callable[[Device], bool]) -> bool:
        """Apply ``change`` to a device and save it if that returns True; False for an unknown device."""
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock, self._file_lock():
            watchers_to_notify.extend(self._reload_if_changed_locked())
            changed, expired_watchers = self._expire(self._clock())
            watchers_to_notify.extend(expired_watchers)
            device = self._devices.get(device_id)
            if device is not None and change(device):
                changed = True
            if changed:
                self._save()
        self._notify_watchers(watchers_to_notify)
        return device is not None

    def revoke(self, device_id: str, *, keep: Collection[str] = (), heir: str = "") -> bool:
        """Forget a device and close its live connections.

        What was paired with its codes ends with it, and with theirs in turn, except devices whose key is in
        ``keep``. With ``heir``, a newer entry of the same device, those stay and count as let in by that one."""
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock, self._file_lock():
            watchers_to_notify.extend(self._reload_if_changed_locked())
            changed, expired_watchers = self._expire(self._clock())
            watchers_to_notify.extend(expired_watchers)
            ended = [device_id] if device_id in self._devices else []
            for maker in ended:    # It grows on the way.
                ended += [made.id for made in self._devices.values() if made.maker == maker and not heir
                          and made.id not in ended and not (made.key and made.key in keep)]
            for one in ended:
                self._drop(one, heir)
                watchers_to_notify.extend((one, notify) for notify in self._watchers.pop(one, ()))
            if ended or changed:
                self._save()
        self._notify_watchers(watchers_to_notify)
        return bool(ended)

    def undo_code(self, code_hash: str) -> bool:
        """End what the code with this ``sha256`` did: the code itself, or the device it made."""
        now = self._clock()
        with self._lock:
            pending = self._take_pairing(code_hash, now) is not None
            device_id, until = self._used_codes.pop(code_hash, ("", 0.0))
        return (until > now and self.revoke(device_id)) or pending

    def watch(self, device_id: str, notify: Callable[[], None]) -> Callable[[], None]:
        """Call ``notify`` once if ``device_id`` is revoked; return an unwatch."""
        stale = False
        watchers_to_notify: list[tuple[str, Callable[[], None]]] = []
        with self._lock:
            watchers_to_notify.extend(self._reload_if_changed_locked())
            device = self._devices.get(device_id)
            if device is None or device_id in self._idle(self._clock()):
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
    "MEMBER_RE",
    "PAIRING_TTL_SECONDS",
    "clean_label",
    "label_from_user_agent",
    "rights_of",
]
