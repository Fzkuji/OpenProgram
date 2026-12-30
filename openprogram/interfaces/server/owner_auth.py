"""Single-owner authentication and request policy for the Web server.

This is the server half: the live :class:`OwnerAuthState` (owner token,
cookie derivation, single-process lock, state files on disk) and the
:class:`OwnerAuthMiddleware` that authenticates every HTTP, SSE, and
WebSocket request before route dispatch, including the ``/api/auth``
endpoints it serves itself: the challenge, the cookie bootstrap, pairing, and
hello and join (``device_doors``).

Origin and token vocabulary comes from :mod:`openprogram.host.security.backend_endpoint`,
which clients also use to reach this server; the dependency runs one way.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import asyncio
import secrets
import sys
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, Callable, Iterable, IO
from urllib.parse import parse_qsl, urlsplit

from openprogram.host._platform import locking
from openprogram.host.security.backend_endpoint import (
    OwnerAuthError,
    _base64url_no_pad,
    _decode_token,
    canonicalize_bind_host,
    canonicalize_origin,
    create_owner_challenge_proof,
    is_loopback_host,
    resolve_effective_origins,
)
from openprogram.interfaces.server.device_access import (
    DeviceRegistry,
    label_from_user_agent,
    rights_of,
)

_log = logging.getLogger(__name__)

_INLINE_SCRIPT_RE = re.compile(
    rb"<script(?P<attributes>[^>]*)>(?P<body>.*?)</script\s*>",
    re.IGNORECASE | re.DOTALL,
)
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
#: The MCP App sandbox page (routes/mcp_app_frame.py), served without owner auth.
MCP_APP_FRAME_PATH = "/mcp-app-frame"
_PUBLIC_FRONTEND_ROUTES = frozenset(
    {
        "",
        "/",
        "/agents",
        "/chat",
        "/chats",
        "/functions",
        "/history",
        "/knowledge",
        "/mcp",
        "/memory",
        "/pending",
        "/plugins",
        "/programs",
        "/applications",
        "/projects",
        "/research",
        "/scheduler",
        "/settings",
        "/skills",
        "/tasks",
    }
)
#: How many requests of devices that hold no credential (``device_doors``) are answered at a time.
_MAX_DOORS = 4
#: Seconds the owner's connections stay open after a new token, so the page that asked for it signs in with it.
_RENEW_SECONDS = 5.0
#: Answered without a credential: whether this server is up and ready.
_PROBES = frozenset({"/healthz", "/readyz", "/healthz/live", "/healthz/ready"})
_PUBLIC_STATIC_FILES = frozenset(
    {
        "/favicon.ico",
        "/icon.svg",
        "/manifest.webmanifest",
    }
)
_PUBLIC_STATIC_PREFIXES = (
    "/_next/",
    "/audio/",
    "/html/",
    "/icons/",
    "/images/",
    "/menu-overlay/",
    "/settings/",
)


def _write_private_text(
    path: Path, content: str, *, expected_revision: str | None = None
):
    if path.name == "token":
        from openprogram.state.files.private import _private_atomic_write

        return _private_atomic_write(
            path,
            lambda handle: handle.write(content.encode("ascii")),
            root=path.parent.parent,
            expected_revision=expected_revision,
        )

    # Non-secret Web access metadata retains its existing lifecycle.
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="ascii", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        from openprogram.host._platform.filesystem import replace_file, restrict_to_user

        replace_file(tmp, path)
        restrict_to_user(path)
        if path.read_text(encoding="ascii") != content:
            path.unlink(missing_ok=True)
            raise OwnerAuthError("private Web state read-back failed")
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


_ENV_TRUE = frozenset({"1", "true", "yes", "on"})


def multi_worker_enabled() -> bool:
    """Return True when multi-worker HTTP serving mode is explicitly enabled."""
    return os.environ.get("OPENPROGRAM_MULTI_WORKER", "").strip().lower() in _ENV_TRUE


def _resolve_cluster_token_bytes() -> bytes | None:
    raw = os.environ.get("OPENPROGRAM_CLUSTER_TOKEN", "").strip()
    if not raw:
        return None
    decoded = _decode_token(raw)
    if decoded is not None and len(decoded) == 32:
        return decoded
    if len(raw) < 16:
        raise OwnerAuthError("OPENPROGRAM_CLUSTER_TOKEN must be at least 16 characters")
    return hmac.digest(b"openprogram-cluster-token-v1", raw.encode("utf-8"), "sha256")


def _win32_lock(fd: int, *, exclusive: bool, nonblocking: bool) -> None:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    flags = (0x2 if exclusive else 0x0) | (0x1 if nonblocking else 0x0)

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    ov = _OVERLAPPED()
    ov.Offset = 0x7FFFFFFE
    ok = ctypes.windll.kernel32.LockFileEx(wintypes.HANDLE(handle), flags, 0, 1, 0, ctypes.byref(ov))
    if not ok:
        err = ctypes.GetLastError()
        if nonblocking and err == 33:  # ERROR_LOCK_VIOLATION
            raise BlockingIOError(err, "lock held by another process")
        raise OSError(err, "LockFileEx failed")


def _win32_unlock(fd: int) -> None:
    import ctypes
    from ctypes import wintypes
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)

    class _OVERLAPPED(ctypes.Structure):
        _fields_ = [
            ("Internal", ctypes.c_void_p),
            ("InternalHigh", ctypes.c_void_p),
            ("Offset", wintypes.DWORD),
            ("OffsetHigh", wintypes.DWORD),
            ("hEvent", wintypes.HANDLE),
        ]

    ov = _OVERLAPPED()
    ov.Offset = 0x7FFFFFFE
    ctypes.windll.kernel32.UnlockFileEx(wintypes.HANDLE(handle), 0, 1, 0, ctypes.byref(ov))


@dataclass
class OwnerAuthState:
    _token_bytes: bytes = field(repr=False)
    owner_principal_id: str
    bind_host: str
    port: int
    effective_origins: frozenset[str]
    # Those of ``effective_origins`` the owner set up for other devices (``ways_in``).
    own_origins: frozenset[str] = frozenset()
    token_path: Path | None = None
    access_snapshot_path: Path | None = None
    _lock_handle: IO[str] | None = field(default=None, repr=False)
    _multi_worker: bool = False
    _win32_shared_lock: bool = False
    # Paired devices. In memory for a state built from a raw token (tests);
    # ``start`` gives it the profile's ``web/devices.json``.
    devices: DeviceRegistry = field(default_factory=DeviceRegistry, repr=False)
    # What ends the owner's open connections (``renew_token``).
    _sessions: set[Callable[[], None]] = field(default_factory=set, repr=False)

    @classmethod
    def from_raw_token(
        cls,
        raw_token: bytes,
        *,
        owner_principal_id: str,
        bind_host: str,
        port: int,
        allowed_origins: Iterable[str],
    ) -> "OwnerAuthState":
        if len(raw_token) != 32:
            raise OwnerAuthError("Web token must be exactly 32 bytes")
        if not re.fullmatch(r"owner/install/[0-9a-f]{16}", owner_principal_id):
            raise OwnerAuthError("owner principal ID is invalid")
        from openprogram.host.security import ways_in

        normalized_bind_host = canonicalize_bind_host(bind_host)
        allowed_origins = tuple(allowed_origins)
        return cls(
            _token_bytes=bytes(raw_token),
            owner_principal_id=owner_principal_id,
            bind_host=normalized_bind_host,
            port=int(port),
            effective_origins=resolve_effective_origins(
                normalized_bind_host, int(port), allowed_origins
            ),
            own_origins=frozenset(ways_in.origins(allowed_origins)),
        )

    def allow_origins(self, added: Iterable[str] = (), removed: Iterable[str] = ()) -> None:
        """Change the Origins this running server answers, without a restart.

        Remote access through a same-host proxy (the embedded Tailscale Funnel) adds its
        address here as it is switched on; the bind address itself only
        changes on the next start.
        """
        from openprogram.host.security.backend_endpoint import canonicalize_origin

        gone = {canonicalize_origin(origin) for origin in removed}
        new = {canonicalize_origin(origin) for origin in added}
        self.effective_origins = frozenset((set(self.effective_origins) - gone) | new)

    @classmethod
    def start(
        cls,
        *,
        state_dir: Path,
        bind_host: str,
        port: int,
        allowed_origins: Iterable[str],
        raw_token: bytes | None = None,
        owner_principal_id: str | None = None,
    ) -> "OwnerAuthState":
        root = Path(state_dir)
        root.mkdir(parents=True, exist_ok=True)
        is_multi = multi_worker_enabled()
        lock_path = root / "web.lock"
        flags = os.O_RDWR | os.O_CREAT
        flags |= getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags, 0o600)
        from openprogram.host._platform.filesystem import restrict_to_user

        try:
            restrict_to_user(lock_path)
        except Exception:
            os.close(fd)
            raise
        handle = os.fdopen(fd, "a+", encoding="utf-8")
        win32_shared = False
        try:
            if is_multi:
                try:
                    import fcntl as _posix_fcntl

                    _posix_fcntl.flock(handle.fileno(), _posix_fcntl.LOCK_SH | _posix_fcntl.LOCK_NB)
                except ImportError:
                    if os.name == "nt":
                        _win32_lock(handle.fileno(), exclusive=False, nonblocking=True)
                        win32_shared = True
                    else:
                        locking.flock(handle.fileno(), locking.LOCK_EX | locking.LOCK_NB)
            else:
                locking.flock(handle.fileno(), locking.LOCK_EX | locking.LOCK_NB)
        except (BlockingIOError, OSError) as exc:
            handle.close()
            raise OwnerAuthError("another Web process is already active") from exc

        try:
            if owner_principal_id is None:
                from openprogram.runtime.permissions.authority import (
                    owner_principal_id as get_owner_principal_id,
                )

                owner_principal_id = get_owner_principal_id()
            token_path = root / "web" / "token"
            access_snapshot_path = root / "web" / "access.json"

            if is_multi:
                boot_path = root / "web.bootstrap.lock"
                boot_fd = os.open(boot_path, flags, 0o600)
                try:
                    restrict_to_user(boot_path)
                except Exception:
                    os.close(boot_fd)
                    raise
                boot_handle = os.fdopen(boot_fd, "a+", encoding="utf-8")
                try:
                    locking.flock(boot_handle.fileno(), locking.LOCK_EX)
                    chosen_raw: bytes | None = bytes(raw_token) if raw_token is not None else _resolve_cluster_token_bytes()
                    reuse_existing = False
                    if chosen_raw is None and token_path.exists():
                        try:
                            decoded_existing = _decode_token(token_path.read_text(encoding="ascii").strip())
                            if decoded_existing is not None and len(decoded_existing) == 32:
                                chosen_raw = decoded_existing
                                reuse_existing = True
                        except OSError:
                            chosen_raw = None
                    if chosen_raw is None:
                        chosen_raw = secrets.token_bytes(32)
                    state = cls.from_raw_token(
                        chosen_raw,
                        owner_principal_id=owner_principal_id,
                        bind_host=bind_host,
                        port=port,
                        allowed_origins=allowed_origins,
                    )
                    state.token_path = token_path
                    state.access_snapshot_path = access_snapshot_path
                    state._lock_handle = handle
                    state._multi_worker = True
                    state._win32_shared_lock = win32_shared
                    state.devices = DeviceRegistry(root / "web" / "devices.json")
                    if not reuse_existing or not token_path.exists():
                        _write_private_text(state.token_path, state.token)
                    if not reuse_existing or not access_snapshot_path.exists():
                        state._write_access()
                    return state
                finally:
                    try:
                        locking.flock(boot_handle.fileno(), locking.LOCK_UN)
                    finally:
                        boot_handle.close()

            state = cls.from_raw_token(
                raw_token if raw_token is not None else secrets.token_bytes(32),
                owner_principal_id=owner_principal_id,
                bind_host=bind_host,
                port=port,
                allowed_origins=allowed_origins,
            )
            state.token_path = token_path
            state.access_snapshot_path = access_snapshot_path
            state._lock_handle = handle
            state._multi_worker = False
            state.devices = DeviceRegistry(root / "web" / "devices.json")
            _write_private_text(state.token_path, state.token)
            state._write_access()
            return state
        except Exception as exc:
            from openprogram.state.files.private import PrivateAtomicWriteError

            if isinstance(exc, PrivateAtomicWriteError) and exc.committed:
                if "state" in locals() and state._lock_handle is handle:
                    state._lock_handle = None
                try:
                    locking.flock(handle.fileno(), locking.LOCK_UN)
                finally:
                    handle.close()
                raise
            if "state" in locals() and state._lock_handle is handle:
                state.close()
            else:
                try:
                    locking.flock(handle.fileno(), locking.LOCK_UN)
                finally:
                    handle.close()
            raise

    def _write_access(self) -> None:
        _write_private_text(
            self.access_snapshot_path,
            json.dumps(
                {
                    "version": 1,
                    "bind_host": self.bind_host,
                    "port": self.port,
                    "effective_origins": sorted(self.effective_origins),
                    "token_fingerprint": self.fingerprint,
                },
                separators=(",", ":"),
                sort_keys=True,
            ),
        )

    def renew_token(self) -> None:
        """A new owner token, as at every start: the old one and its cookie are refused at once, and what is open with
        them ends a moment later, when the page that asked has the new one (``renewed_token``). Several workers on one
        state folder keep theirs, which each of them has read at its start."""
        if self._multi_worker:
            return
        self._token_bytes = secrets.token_bytes(32)
        if self.token_path is not None and self.access_snapshot_path is not None:
            _write_private_text(self.token_path, self.token)
            self._write_access()
        sessions, self._sessions = self._sessions, set()
        for end in sessions:
            try:
                end()
            except RuntimeError:
                _log.debug("a connection of the owner had ended", exc_info=True)

    def watch_token(self, notify: Callable[[], None]) -> Callable[[], None]:
        """Call ``notify`` once when the owner token is replaced; return an unwatch."""
        self._sessions.add(notify)
        return lambda: self._sessions.discard(notify)

    @property
    def token(self) -> str:
        cached = getattr(self, "_cached_token", None)
        if cached is not None and cached[0] == self._token_bytes:
            return cached[1]
        val = _base64url_no_pad(self._token_bytes)
        self._cached_token = (self._token_bytes, val)
        return val

    @property
    def fingerprint(self) -> str:
        cached = getattr(self, "_cached_fingerprint", None)
        if cached is not None and cached[0] == self._token_bytes:
            return cached[1]
        val = f"sha256:{hashlib.sha256(self._token_bytes).hexdigest()[:12]}"
        self._cached_fingerprint = (self._token_bytes, val)
        return val

    @property
    def cookie_name(self) -> str:
        cached = getattr(self, "_cached_cookie_name", None)
        if cached is not None and cached[0] == self.owner_principal_id:
            return cached[1]
        installation_id = self.owner_principal_id.rsplit("/", 1)[-1]
        val = f"openprogram_owner_{installation_id}"
        self._cached_cookie_name = (self.owner_principal_id, val)
        return val

    @property
    def device_cookie_name(self) -> str:
        cached = getattr(self, "_cached_device_cookie_name", None)
        if cached is not None and cached[0] == self.owner_principal_id:
            return cached[1]
        installation_id = self.owner_principal_id.rsplit("/", 1)[-1]
        val = f"openprogram_device_{installation_id}"
        self._cached_device_cookie_name = (self.owner_principal_id, val)
        return val

    @property
    def cookie_value(self) -> str:
        cached = getattr(self, "_cached_cookie_value", None)
        if cached is not None and cached[0] == self._token_bytes:
            return cached[1]
        val = _base64url_no_pad(
            hmac.digest(
                self._token_bytes,
                b"openprogram-web-cookie-v1",
                "sha256",
            )
        )
        self._cached_cookie_value = (self._token_bytes, val)
        return val

    @property
    def authority(self) -> dict[str, str]:
        cached = getattr(self, "_cached_authority", None)
        if cached is not None and cached[0] == self.owner_principal_id:
            return dict(cached[1])
        from openprogram.runtime.permissions.authority import owner_authority

        base = owner_authority(self.owner_principal_id)
        self._cached_authority = (self.owner_principal_id, base)
        return dict(base)

    def verify_token(self, value: str) -> bool:
        raw = _decode_token(value)
        return raw is not None and hmac.compare_digest(raw, self._token_bytes)

    def verify_bearer(self, value: str) -> bool:
        """The owner token or the credential of a paired device that acts as the owner."""
        if self.verify_token(value):
            return True
        device_id = self.devices.verify(value)
        return device_id is not None and self.device_authority(device_id) == self.authority

    def device_authority(self, device_id: str) -> dict | None:
        """What a paired device may do here, None for nothing (``device_access.rights_of``)."""
        return rights_of(self.devices.row(device_id), self.authority)

    def close(self) -> None:
        if self._lock_handle is None:
            return
        should_unlink = True
        if getattr(self, "_multi_worker", False):
            try:
                if getattr(self, "_win32_shared_lock", False):
                    # On Windows, release shared range first then test non-blocking exclusive LockFileEx.
                    _win32_unlock(self._lock_handle.fileno())
                    self._win32_shared_lock = False
                    _win32_lock(self._lock_handle.fileno(), exclusive=True, nonblocking=True)
                    _win32_unlock(self._lock_handle.fileno())
                else:
                    locking.flock(self._lock_handle.fileno(), locking.LOCK_EX | locking.LOCK_NB)
            except (BlockingIOError, OSError):
                # Other workers still hold shared locks on web.lock; keep shared token intact.
                should_unlink = False
        if should_unlink and self.token_path is not None:
            try:
                if self.token_path.read_text(encoding="ascii") == self.token:
                    self.token_path.unlink()
            except OSError:
                pass
        if should_unlink and self.access_snapshot_path is not None:
            try:
                payload = json.loads(
                    self.access_snapshot_path.read_text(encoding="ascii")
                )
                if payload.get("token_fingerprint") == self.fingerprint:
                    self.access_snapshot_path.unlink()
            except (OSError, ValueError, AttributeError):
                pass
        handle, self._lock_handle = self._lock_handle, None
        try:
            if getattr(self, "_win32_shared_lock", False):
                _win32_unlock(handle.fileno())
                self._win32_shared_lock = False
            else:
                locking.flock(handle.fileno(), locking.LOCK_UN)
        finally:
            handle.close()


def renewed_token(scope, before: str) -> dict[str, str]:
    """The owner token as ``token``, for the page of the owner whose request had it replaced; ``before`` was the old
    one. Nobody else is told."""
    from openprogram.interfaces.server.rbac import limited_access

    token = scope["app"].state.owner_auth.token
    if token == before or (scope.get("state") or {}).get("device_id") is not None or limited_access(scope):
        return {}
    return {"token": token}


def _headers(scope) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for key, value in scope.get("headers") or []:
        result.setdefault(key.decode("latin-1").lower(), []).append(
            value.decode("latin-1")
        )
    return result


def _one_header(headers: dict[str, list[str]], name: str) -> str | None:
    values = headers.get(name, [])
    if len(values) > 1 or (values and "," in values[0]):
        raise OwnerAuthError(f"invalid {name} header")
    return values[0] if values else None


#: The phone app's page origin (apps/mobile). Its WebSocket cannot set headers, so it names its
#: credential in the handshake's subprotocols; nothing else is accepted from this origin.
APP_ORIGIN = "openprogram://app"
APP_SUBPROTOCOL = "openprogram.v1"
APP_BEARER_PREFIX = "openprogram.bearer."


def _app_socket_bearer(scope, headers: dict[str, list[str]]) -> str | None:
    """The credential an app WebSocket offers as a subprotocol, or None.

    Only a WebSocket whose Origin is exactly the app's and that carries no
    Authorization header qualifies. The bearer entry is removed from the
    scope, so the application never sees it.
    """
    if scope.get("type") != "websocket" or "authorization" in headers:
        return None
    origins = headers.get("origin", [])
    if len(origins) != 1 or origins[0].strip() != APP_ORIGIN:
        return None
    offered = [item.strip() for value in headers.get("sec-websocket-protocol", []) for item in value.split(",")]
    tokens = [item[len(APP_BEARER_PREFIX):] for item in offered if item.startswith(APP_BEARER_PREFIX)]
    if len(tokens) != 1 or APP_SUBPROTOCOL not in offered:
        return None
    scope["subprotocols"] = [item for item in scope.get("subprotocols") or [] if not item.startswith(APP_BEARER_PREFIX)]
    scope["headers"] = [
        (key, APP_SUBPROTOCOL.encode("latin-1") if key.lower() == b"sec-websocket-protocol" else value)
        for key, value in scope.get("headers") or []
    ]
    return tokens[0]


def _app_socket_sender(send):
    """Accept an app WebSocket with ``openprogram.v1``, the subprotocol it asked for."""

    async def wrapped(message):
        if message.get("type") == "websocket.accept" and not message.get("subprotocol"):
            message = {**message, "subprotocol": APP_SUBPROTOCOL}
        await send(message)

    return wrapped


def _peer_is_loopback(scope) -> bool:
    client = scope.get("client")
    return bool(client and is_loopback_host(str(client[0])))


def _request_origin(
    scope,
    headers: dict[str, list[str]],
    state: OwnerAuthState,
) -> tuple[str, str | None]:
    host = _one_header(headers, "host")
    if not host:
        raise OwnerAuthError("missing Host header")
    scheme = str(scope.get("scheme") or "http").lower()
    if _peer_is_loopback(scope):
        forwarded = _one_header(headers, "x-forwarded-proto")
    else:
        forwarded = None
    if forwarded is not None:
        if forwarded.lower() not in {"http", "https"}:
            raise OwnerAuthError("invalid forwarded scheme")
        scheme = forwarded.lower()
    browser_scheme = "https" if scheme in {"https", "wss"} else "http"
    request_origin = canonicalize_origin(f"{browser_scheme}://{host}")
    if request_origin not in state.effective_origins:
        raise OwnerAuthError("request origin is not allowed")

    origin = _one_header(headers, "origin")
    if origin is not None:
        if origin.strip().lower() == "null":
            raise OwnerAuthError("opaque Origin")
        canonical_origin = canonicalize_origin(origin)
        if canonical_origin != request_origin:
            # A browser always sends the Origin that matches the Host it
            # dialled, so a mismatch there is CSRF and stays fatal. Native
            # clients (the Node TUI) reach the loopback listener by IP but
            # present the canonical effective Origin, which is a different
            # spelling of the same server. Tolerate that only for a bearer
            # request: bearer is a stronger credential than Origin, and it
            # is never attached ambiently the way a cookie is, so no CSRF
            # reasoning depends on it. Cookie requests keep the exact match
            # enforced below.
            bearer_provided, bearer_token = _bearer_token(headers)
            if not (
                bearer_provided
                and canonical_origin in state.effective_origins
                and state.verify_bearer(bearer_token)
            ):
                raise OwnerAuthError("Origin does not match request origin")
    if (_one_header(headers, "sec-fetch-site") or "").lower() == "cross-site":
        raise OwnerAuthError("cross-site request")
    return request_origin, origin


def _cookie_value(headers: dict[str, list[str]], name: str) -> str | None:
    raw = _one_header(headers, "cookie")
    if raw is None:
        return None
    try:
        cookie = SimpleCookie(raw)
    except Exception:
        return None
    morsel = cookie.get(name)
    return morsel.value if morsel is not None else None


def _bearer_token(headers: dict[str, list[str]]) -> tuple[bool, str]:
    value = _one_header(headers, "authorization")
    if value is None:
        return False, ""
    scheme, separator, token = value.partition(" ")
    if not separator or scheme.lower() != "bearer":
        return True, ""
    return True, token


def _public_shell(scope) -> bool:
    """A page of the App or a file it is made of. Neither holds anything of the
    owner's: the page asks for that once it is open, and says when it isn't
    signed in. A conversation's link (``/s/<id>``) gets the same page for
    every id."""
    if scope.get("type") != "http" or scope.get("method") not in {"GET", "HEAD"}:
        return False
    path = str(scope.get("path") or "/")
    route = path.removesuffix(".html").removesuffix(".txt")
    return (
        route in _PUBLIC_FRONTEND_ROUTES
        or (path.startswith("/s/") and path.count("/") == 2)
        or path in _PUBLIC_STATIC_FILES
        or path.startswith(_PUBLIC_STATIC_PREFIXES)
        or path == "/docs"
        or path.startswith("/docs/")
    )


def _json_body(error: str) -> bytes:
    return json.dumps({"error": error}, separators=(",", ":")).encode("utf-8")


async def _empty_response(send, status: int) -> None:
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"cache-control", b"no-store"),
                (b"content-length", b"0"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": b""})


async def _json_response(send, value: dict, status: int = 200) -> None:
    body = json.dumps(value, separators=(",", ":")).encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


def _openai_path(scope) -> bool:
    """A request to the OpenAI-compatible endpoints, whose clients read
    refusals in OpenAI's error shape (``routes/openai_compatible.py``)."""
    path = str(scope.get("path") or "")
    return scope.get("type") == "http" and (path == "/v1" or path.startswith("/v1/"))


async def _http_response(
    send,
    status: int,
    error: str,
    *,
    openai: bool = False,
    www_authenticate: str | None = None,
) -> None:
    if openai:
        from openprogram.interfaces.server.routes.openai_compatible import auth_error_body

        body = auth_error_body(error)
    else:
        body = _json_body(error)
    headers = [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
    ]
    if www_authenticate:
        headers.append((b"www-authenticate", www_authenticate.encode("latin-1", "ignore")))
    elif status == 401:
        headers.append((b"www-authenticate", b'Bearer realm="OpenProgram"'))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


async def _gateway_self_proof(scope, send, path: str) -> bool:
    """``GET /gateway/openai/v1?self=<nonce>`` without a key is answered with
    the gateway's name and its proof alone (magpie ``selfproof.go``: any magpie
    answers ``GET /?self=`` to anyone). The proof is an HMAC under a secret
    that never leaves this computer, so it tells a caller nothing; the info a
    key unlocks (the model list) is left out. ``False`` for any other request."""
    if scope.get("method") != "GET" or path.rstrip("/") != "/gateway/openai/v1":
        return False
    from urllib.parse import parse_qs
    from openprogram.models.gateway import self_proof
    query = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
    nonce = (query.get(self_proof.PARAM) or [""])[0]
    if not nonce or len(nonce) > self_proof.NONCE_MAX:
        return False
    found = self_proof.proof(nonce)
    if not found:
        return False
    body = json.dumps({"name": self_proof.NAME, self_proof.PARAM: found}, separators=(",", ":")).encode("utf-8")
    await send({"type": "http.response.start", "status": 200, "headers": [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
    ]})
    await send({"type": "http.response.body", "body": body})
    return True


async def _gateway_refusal(send, path: str) -> None:
    """401 in the error shape of the gateway protocol the client speaks."""
    message = "Missing or invalid OpenProgram gateway key."
    if path.startswith("/gateway/anthropic/"):
        payload = {"type": "error", "error": {"type": "authentication_error", "message": message}}
    elif path.startswith("/gateway/gemini/"):
        payload = {"error": {"code": 401, "message": message, "status": "UNAUTHENTICATED"}}
    elif path.startswith("/gateway/ollama/api/"):
        payload = {"error": message}
    else:
        payload = {"error": {"message": message, "type": "authentication_error",
                             "param": None, "code": "invalid_api_key"}}
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    await send({"type": "http.response.start", "status": 401, "headers": [
        (b"content-type", b"application/json"),
        (b"content-length", str(len(body)).encode("ascii")),
        (b"cache-control", b"no-store"),
        (b"www-authenticate", b'Bearer realm="OpenProgram"'),
    ]})
    await send({"type": "http.response.body", "body": body})


async def _websocket_response(send, status: int, error: str, scope) -> None:
    if "websocket.http.response" in (scope.get("extensions") or {}):
        body = _json_body(error)
        headers = [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
        ]
        if status == 401:
            headers.append((b"www-authenticate", b'Bearer realm="OpenProgram"'))
        await send(
            {
                "type": "websocket.http.response.start",
                "status": status,
                "headers": headers,
            }
        )
        await send({"type": "websocket.http.response.body", "body": body})
    else:
        await send({"type": "websocket.close", "code": 1008})


def _replace_header(
    headers: list[tuple[bytes, bytes]], name: bytes, value: bytes
) -> None:
    lowered = name.lower()
    headers[:] = [(key, val) for key, val in headers if key.lower() != lowered]
    headers.append((name, value))


def _shell_content_security_policy(
    body: bytes = b"", *, frame_ancestors: str = "'none'"
) -> bytes:
    from openprogram.interfaces.server.frontend import recent_live_upstream

    if recent_live_upstream() is not None:
        return (
            f"object-src 'none'; base-uri 'none'; frame-ancestors {frame_ancestors}; "
            "script-src 'self' 'unsafe-inline' 'unsafe-eval' 'wasm-unsafe-eval'; "
            "worker-src 'self' blob:; connect-src 'self' ws: blob:"
        ).encode("ascii")
    hashes = []
    for match in _INLINE_SCRIPT_RE.finditer(body):
        if re.search(rb"\bsrc\s*=", match.group("attributes"), re.IGNORECASE):
            continue
        digest = base64.b64encode(hashlib.sha256(match.group("body")).digest()).decode(
            "ascii"
        )
        hashes.append(f"'sha256-{digest}'")
    # 'wasm-unsafe-eval' lets the page compile WebAssembly (3D model and
    # Gaussian-splat decoders) without allowing eval() of JavaScript; the
    # same decoders run in workers the page's own scripts start from blob
    # URLs, which only same-origin script can mint.
    script_sources = " ".join(("'self'", "'wasm-unsafe-eval'", *hashes))
    return (
        f"object-src 'none'; base-uri 'none'; frame-ancestors {frame_ancestors}; "
        f"script-src {script_sources}; worker-src 'self' blob:; connect-src 'self' blob:"
    ).encode("ascii")


def _response_sender(send, *, no_store: bool, shell: bool, frameable: bool = False):
    pending_start = None
    html_body = bytearray()

    async def wrapped(message):
        nonlocal pending_start
        if message.get("type") == "http.response.start":
            headers = list(message.get("headers") or [])
            if no_store:
                _replace_header(headers, b"cache-control", b"no-store")
            if shell:
                _replace_header(
                    headers,
                    b"x-frame-options",
                    b"SAMEORIGIN" if frameable else b"DENY",
                )
                _replace_header(headers, b"referrer-policy", b"no-referrer")
                _replace_header(headers, b"x-content-type-options", b"nosniff")
                content_type = next(
                    (
                        value.lower()
                        for name, value in headers
                        if name.lower() == b"content-type"
                    ),
                    b"",
                )
                if content_type.startswith(b"text/html"):
                    pending_start = {**message, "headers": headers}
                    return
                _replace_header(
                    headers,
                    b"content-security-policy",
                    _shell_content_security_policy(
                        frame_ancestors="'self'" if frameable else "'none'"
                    ),
                )
            message = {**message, "headers": headers}
        elif pending_start is not None and message.get("type") == "http.response.body":
            html_body.extend(message.get("body") or b"")
            if message.get("more_body"):
                return
            headers = list(pending_start.get("headers") or [])
            _replace_header(
                headers,
                b"content-security-policy",
                _shell_content_security_policy(
                    bytes(html_body),
                    frame_ancestors="'self'" if frameable else "'none'",
                ),
            )
            await send({**pending_start, "headers": headers})
            pending_start = None
            message = {**message, "body": bytes(html_body)}
        await send(message)

    return wrapped


async def _read_small_body(receive, limit: int) -> bytes | None:
    """The request body, or None when it is larger than ``limit``."""
    body = bytearray()
    too_large = False
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            return None
        chunk = message.get("body") or b""
        if len(body) + len(chunk) > limit:
            too_large = True
        elif not too_large:
            body.extend(chunk)
        if not message.get("more_body"):
            break
    return None if too_large else bytes(body)


def _strict_json(body: bytes):
    """Parse JSON that has no duplicate keys; None when it does not parse."""

    def pairs(values):
        result = {}
        for key, value in values:
            if key in result:
                raise ValueError("duplicate key")
            result[key] = value
        return result

    try:
        return json.loads(body, object_pairs_hook=pairs)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return None


#: Desktop apps whose plugins call the gateway from the app's own window
#: (magpie ``internal/gateway/cors.go`` ``appOrigins``, MIT License): an
#: Origin only that app's window sends.
GATEWAY_APP_ORIGINS = frozenset({"app://obsidian.md"})

#: The one app window let into the gateway with no key, and the path it is
#: given (Copilot for Obsidian, gateway ``agents/obsidian.py``): its settings
#: live in the vault, which is synced and published, so its address holds no
#: key (magpie ``cors.go``: Obsidian gets in keyless).
_KEYLESS_APP = ("app://obsidian.md", "/gateway/agent/obsidian/")

#: Where the gateway lends an MCP server OpenProgram is signed in to
#: (gateway ``mcp_forward.PATH``): no request with an Origin gets there.
GATEWAY_MCP_PATH = "/gateway/mcp/"

#: Where the gateway's image MCP server keeps the images it made for an hour
#: (gateway ``mcp_image.py``): a GET there opens one by the token in its
#: URL, which the route checks, with no key, in a browser too (magpie
#: ``ImageMCPFiles``).
GATEWAY_IMAGE_FILES = "/gateway/mcp/openprogram/image/files/"


def _gateway_image_file(scope) -> bool:
    """A GET of one kept image with its token: let in for the route to check
    the token."""
    if scope.get("type") != "http" or scope.get("method") not in ("GET", "HEAD"):
        return False
    path = str(scope.get("path") or "")
    name = path[len(GATEWAY_IMAGE_FILES):] if path.startswith(GATEWAY_IMAGE_FILES) else ""
    return bool(name) and "/" not in name and b"t=" in (scope.get("query_string") or b"")


#: Where the gateway serves an artifact's page (gateway ``mcp_artifacts.py``):
#: a browser on this computer opens it with no key, as magpie's ``/a/``,
#: since its id (128 random bits) is what opens it; its runtime's calls
#: under ``_api/`` carry the page's own token, which the route checks.
GATEWAY_ARTIFACTS = "/gateway/artifacts/"


def _gateway_artifact(scope, headers: dict[str, list[str]]) -> bool:
    """A request for an artifact's page, a file of it or its runtime's call,
    from this computer straight to its own name (a loopback peer and Host,
    nothing forwarded): let in for the route to serve it in its sandbox. Its
    room's socket (``<page>/_api/live``, artifact_room.py) is let in so too:
    the page's token opens it, as every runtime call."""
    path = str(scope.get("path") or "")
    if scope.get("type") == "websocket":
        if not path.endswith("/_api/live"):
            return False
    elif scope.get("type") != "http" or scope.get("method") not in ("GET", "HEAD", "POST"):
        return False
    return path.startswith(GATEWAY_ARTIFACTS) and direct_from_here(scope, headers)


#: Where a page the user shared is served to anyone with its link, through
#: this computer's public address (gateway ``artifact_share.py``): the link's
#: page, the page in its sandbox, a visitor's sign-in, a session and the
#: page's data, names and room, each checked by the route (a share's id, a
#: visitor's key, a session's signed token). Nothing under it is an owner API.
GATEWAY_SHARED = "/gateway/shared/"
_GATEWAY_SHARED_SOCKET = re.compile(r"^/gateway/shared/[a-z2-7]{16}/_api/rt/live$")
_GATEWAY_ARTIFACT_BLOB = re.compile(r"^/gateway/artifacts/_blob/[a-z2-7]{32}$")


def _gateway_shared(scope) -> bool:
    """A request for a shared page, from anywhere and with no key: under
    ``/gateway/shared/`` a read, a POST or PATCH of its own calls, or its room's
    socket; and a read of an asset at its own address, which the route serves
    only while its page is shared."""
    path = str(scope.get("path") or "")
    if scope.get("type") == "websocket":
        return bool(_GATEWAY_SHARED_SOCKET.match(path))
    if scope.get("type") != "http":
        return False
    method = scope.get("method")
    if _GATEWAY_ARTIFACT_BLOB.match(path):
        return method in ("GET", "HEAD")
    return path.startswith(GATEWAY_SHARED) and method in ("GET", "HEAD", "POST", "PATCH")


def _gateway_keyless_app(scope, headers: dict[str, list[str]], origin: str | None) -> bool:
    """Obsidian's own window on this computer calling its gateway path: an
    HTTP request from a loopback peer to a loopback Host, nothing forwarded,
    with Obsidian's Origin."""
    want_origin, prefix = _KEYLESS_APP
    if origin != want_origin or scope.get("type") != "http":
        return False
    if not str(scope.get("path") or "").startswith(prefix):
        return False
    return direct_from_here(scope, headers)


#: Headers a proxy adds: a request carrying any came through one, so it is
#: not one this computer made straight to the listener.
_FORWARDED = ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip")


def direct_from_here(scope, headers: dict[str, list[str]] | None = None) -> bool:
    """A request from a loopback peer to one loopback Host, nothing forwarded:
    what a keyless way into the gateway asks of a caller, and what goes
    uncompressed (``ws_protocol``). ``headers`` are the scope's when left out."""
    if headers is None:
        headers = _headers(scope)
    if not _peer_is_loopback(scope):
        return False
    if any(name in headers for name in _FORWARDED):
        return False
    hosts = headers.get("host", [])
    if len(hosts) != 1:
        return False
    host = hosts[0].strip()
    name = host[1:host.find("]")] if host.startswith("[") and "]" in host else host.rsplit(":", 1)[0]
    return is_loopback_host(name)


def _keyless_agent(headers: dict[str, list[str]], scope) -> bool:
    """A request at a connected keyless agent's own path,
    ``/gateway/agent/<id>/…`` (``Agent.keyless``: OpenBot, which hands the
    OpenCode it runs no key, magpie ``AgentPath``): let in with no key from
    this computer only (a loopback peer and Host, nothing forwarded) and from
    no web page (no ``Origin``)."""
    from openprogram.models.gateway.attribution import path_agent
    agent_id = path_agent(scope)
    if not agent_id or headers.get("origin") or not direct_from_here(scope, headers):
        return False
    from openprogram.models.gateway import stash
    from openprogram.models.gateway.agents import find
    agent = find(agent_id)
    if agent is None or not agent.keyless:
        return False
    try:
        return stash.entry(agent.id) is not None
    except stash.StashUnreadable:
        return False


def _rooted_agent(agent_id: str | None, headers: dict[str, list[str]], scope) -> bool:
    """A request for one of a connected agent's ``root_paths`` (Muse Code's
    model list, at its endpoint host's root, where the key in its address
    can't reach): let in with no key from this computer only (a loopback peer
    and Host, nothing forwarded, as for Obsidian), and from no web page (no
    ``Origin``, which a browser sends on such a request)."""
    if not agent_id or headers.get("origin") or not direct_from_here(scope, headers):
        return False
    from openprogram.models.gateway import stash
    try:
        return stash.entry(agent_id) is not None
    except stash.StashUnreadable:
        return False


def _gateway_app_origin(scope, headers: dict[str, list[str]]) -> str | None:
    if scope.get("type") != "http" or not str(scope.get("path") or "").startswith("/gateway/"):
        return None
    origins = headers.get("origin", [])
    if len(origins) != 1:
        return None
    origin = origins[0].strip().rstrip("/").lower()
    return origin if origin in GATEWAY_APP_ORIGINS else None


async def _gateway_preflight(send, origin: str, headers: dict[str, list[str]]) -> None:
    out = [(b"access-control-allow-origin", origin.encode("latin-1")), (b"vary", b"Origin"),
           (b"access-control-allow-methods", b"GET, POST, OPTIONS"), (b"access-control-max-age", b"600"),
           (b"content-length", b"0")]
    asked = ",".join(headers.get("access-control-request-headers", []))
    if asked and all(part.strip().replace("-", "").isalnum() for part in asked.split(",") if part.strip()):
        out.append((b"access-control-allow-headers", asked.encode("latin-1")))
    await send({"type": "http.response.start", "status": 204, "headers": out})
    await send({"type": "http.response.body", "body": b""})


def _gateway_cors_sender(send, origin: str):
    async def wrapped(message):
        if message.get("type") == "http.response.start":
            message = dict(message)
            message["headers"] = [*list(message.get("headers") or []),
                                  (b"access-control-allow-origin", origin.encode("latin-1")), (b"vary", b"Origin")]
        await send(message)
    return wrapped


def _is_public_saml_request(path: str, method: str) -> bool:
    if not path.startswith("/api/auth/saml/"):
        return False
    if method in {"GET", "HEAD"} and (path.endswith("/metadata") or path.endswith("/login")):
        return True
    return method == "POST" and path.endswith("/acs")


_SANDBOX_PREVIEW_PATH_RE = re.compile(
    r"^/api/sandboxes/[A-Za-z0-9._-]+/preview/[0-9]+(?:/.*)?$"
)
_SANDBOX_PREVIEW_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


def _is_sandbox_preview_token_request(
    scope: dict[str, Any],
    path: str,
    headers: dict[str, list[str]],
) -> bool:
    if scope.get("type") != "http":
        return False
    method = str(scope.get("method") or "GET").upper()
    if method not in _SANDBOX_PREVIEW_METHODS:
        return False
    if not _SANDBOX_PREVIEW_PATH_RE.fullmatch(path):
        return False
    hdr_vals = headers.get("x-openprogram-preview-token") or []
    if any(str(v).strip() for v in hdr_vals):
        return True
    raw_qs = (scope.get("query_string") or b"").decode("latin-1")
    if "preview_token=" in raw_qs:
        from urllib.parse import parse_qs

        qs = parse_qs(raw_qs)
        if any(str(v).strip() for v in qs.get("preview_token", ())):
            return True
    return False


_VISUAL_TAKEOVER_WS_RE = re.compile(
    r"^/api/visual-sessions/[A-Za-z0-9._-]+/stream$"
)
_VISUAL_TAKEOVER_POST_RE = re.compile(
    r"^/api/visual-sessions/[A-Za-z0-9._-]+/takeover$"
)


def _is_visual_takeover_token_request(
    scope: dict[str, Any],
    path: str,
    headers: dict[str, list[str]],
) -> bool:
    scope_type = scope.get("type")
    if scope_type == "websocket" and _VISUAL_TAKEOVER_WS_RE.fullmatch(path):
        hdr_vals = headers.get("x-openprogram-takeover-token") or []
        if any(str(v).strip() for v in hdr_vals):
            return True
        raw_qs = (scope.get("query_string") or b"").decode("latin-1")
        if "takeover_token=" in raw_qs:
            from urllib.parse import parse_qs

            qs = parse_qs(raw_qs)
            if any(str(v).strip() for v in qs.get("takeover_token", ())):
                return True
        return False
    if scope_type == "http" and str(scope.get("method") or "GET").upper() == "POST":
        if _VISUAL_TAKEOVER_POST_RE.fullmatch(path):
            hdr_vals = headers.get("x-openprogram-takeover-token") or []
            if any(str(v).strip() for v in hdr_vals):
                return True
    return False


def _names_office_host(scope: dict[str, Any]) -> bool:
    """Whether a Host header may name an Office host; the ``office_editor`` service checks the whole of it."""
    return any(name.lower() == b"host" and b".office.localhost" in value
               for name, value in scope.get("headers") or ())


def _shared_link(scope, headers: dict[str, list[str]]):
    """What answers a request for a shared link here, or None (``share_app.py``)."""
    from openprogram.interfaces.server.share_app import tailnet_request
    return tailnet_request(scope, headers)


def _this_computer() -> dict[str, str]:
    """This OpenProgram and its computer, as the handshake names them. Reads files."""
    from openprogram.interfaces.server.handshake import host_identity

    return host_identity()


def _device_doors():
    """The module ``device_doors``, loaded when a device first asks. Reads files."""
    from openprogram.interfaces.server import device_doors

    return device_doors


class OwnerAuthMiddleware:
    """Authenticate HTTP, SSE, and WebSocket before route dispatch."""

    def __init__(self, app, auth_state: OwnerAuthState, office=None, mesh_store=None) -> None:
        self.app = app
        self.auth_state = auth_state
        # ``office()`` is the ``office_editor`` service, or ``None`` while that
        # application is disabled; then no Office host origin exists.
        self.office = office
        self.mesh_store = mesh_store
        self._doors = asyncio.Semaphore(_MAX_DOORS)

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        # Looking the service up loads the Programs layer when nothing has yet:
        # only for a request that names an Office host, and never on the loop.
        office = (await asyncio.to_thread(self.office)
                  if self.office is not None and _names_office_host(scope) else None)
        if office is not None and office.is_office_host(scope, self.auth_state.port):
            if scope["type"] == "websocket":
                await _websocket_response(send, 403, "office_asset_method_rejected", scope)
                return
            frame_ancestors = "'self' " + " ".join(sorted(self.auth_state.effective_origins))
            await office.serve_asset(scope, receive, send, self.auth_state.port, frame_ancestors)
            return
        headers = _headers(scope)
        if str(scope.get("path") or "").startswith("/share/"):
            # A shared link opened from the owner's tailnet through the built-in Tailscale. It gets the
            # links' own application, which knows no sign-in; anything else goes on as for any path.
            if (shared := await asyncio.to_thread(_shared_link, scope, headers)) is not None:
                await shared(scope, receive, send)
                return
        app_bearer = _app_socket_bearer(scope, headers)
        if app_bearer is not None:
            # From here on the app socket is a native bearer client: no
            # Origin to match, the credential as Authorization.
            headers.pop("origin", None)
            headers.pop("sec-fetch-site", None)
            headers["authorization"] = [f"Bearer {app_bearer}"]
            send = _app_socket_sender(send)
        # Sandboxed application module imports have Origin: null and no owner
        # credential. Their URL grants only reads of one immutable UI tree.
        asset_path = str(scope.get("path") or "")
        if scope["type"] == "http" and scope.get("method") == "GET" and asset_path.startswith("/application-assets/"):
            parts = asset_path.split("/", 5)
            if len(parts) == 6 and "x-openprogram-ui-check" not in headers:
                from openprogram.programs._host.ui.state import asset_definition
                try:
                    asset_definition(parts[2], parts[3], parts[4])
                    # Still validate the destination Host against the active
                    # listener. Only the opaque source Origin is exempt here.
                    _request_origin(scope, {k: v for k, v in headers.items() if k not in {"origin", "sec-fetch-site"}}, self.auth_state)
                except (OwnerAuthError, FileNotFoundError, ValueError):
                    await _http_response(send, 403, "application_resource_rejected")
                    return
                await self.app(scope, receive, send)
                return
        if _gateway_artifact(scope, headers):
            # An artifact's page runs in a sandbox of its own (an opaque
            # origin), so its scripts' reads and its runtime's calls come with
            # Origin: null, cross-site; the Host is still checked below, and
            # the route checks the page's token on each call (mcp_artifacts.py).
            headers.pop("origin", None)
            headers.pop("sec-fetch-site", None)
        shared_page = _gateway_shared(scope)
        if shared_page and (scope.get("method") in ("GET", "HEAD")
                            or [value.strip() for value in headers.get("origin", [])] == ["null"]):
            # A shared page in its sandbox, and its runtime's calls, come with
            # Origin: null, cross-site, as an artifact's do; the link's page's
            # own calls and socket keep their Origin, checked below.
            headers.pop("origin", None)
            headers.pop("sec-fetch-site", None)
        gateway_app = _gateway_app_origin(scope, headers)
        keyless_app = _gateway_keyless_app(scope, headers, gateway_app)
        if gateway_app is not None:
            # A desktop app's own window calling the gateway (Copilot for
            # Obsidian, gateway agents/obsidian.py): its Origin is one only
            # that app sends, so it is answered CORS; the Host is checked as
            # for any request. Obsidian's window on this computer, at its own
            # path, needs no key (_gateway_keyless_app); anything else does.
            try:
                _request_origin(scope, {k: v for k, v in headers.items() if k not in {"origin", "sec-fetch-site"}},
                                self.auth_state)
            except OwnerAuthError:
                await _http_response(send, 403, "request_origin_rejected", openai=_openai_path(scope))
                return
            if scope.get("method") == "OPTIONS":
                await _gateway_preflight(send, gateway_app, headers)
                return
            headers.pop("origin", None)
            headers.pop("sec-fetch-site", None)
            send = _gateway_cors_sender(send, gateway_app)
        path = str(scope.get("path") or "")
        method = str(scope.get("method") or "GET").upper()
        origin_headers = headers
        if scope["type"] == "http" and _is_public_saml_request(path, method):
            # Browser HTTP-POST SAML ACS callbacks arrive cross-site from the IdP form.
            # Keep Host validation active while stripping cross-site Origin / Sec-Fetch-Site.
            origin_headers = {k: v for k, v in headers.items() if k not in {"origin", "sec-fetch-site"}}
        try:
            request_origin, origin = _request_origin(scope, origin_headers, self.auth_state)
        except OwnerAuthError:
            if scope["type"] == "websocket":
                await _websocket_response(send, 403, "request_origin_rejected", scope)
            else:
                await _http_response(send, 403, "request_origin_rejected",
                                     openai=_openai_path(scope))
            return

        if scope["type"] == "http" and "x-openprogram-ui-check" in headers:
            # No API/bootstrap traffic is needed by current UI checks. This
            # rejection precedes every handler, including cookie bootstrap.
            await _http_response(send, 409, "ui_verification_active")
            return
        if scope["type"] == "http" and path == "/api/auth/challenge":
            await self._challenge(scope, send)
            return
        if scope["type"] == "http" and path == "/api/auth/bootstrap":
            await self._bootstrap(scope, receive, send, headers, request_origin, origin)
            return
        if scope["type"] == "http" and path == "/api/auth/pair":
            await self._pair(scope, receive, send, headers, request_origin, origin)
            return
        if scope["type"] == "http" and path in ("/api/auth/hello", "/api/auth/join"):
            await self._door(scope, receive, send, headers, origin, path)
            return

        if scope["type"] == "http" and scope.get("method") == "POST" and (
            (path.startswith("/hooks/") and path.count("/") == 2)
            or (path.startswith("/hooks/triggers/") and path.count("/") == 3)
            or (path.startswith("/hooks/channels/") and path.count("/") == 4)
            or (path.startswith("/api/forge/webhooks/") and path.count("/") == 4)
        ):
            # A Scheduler webhook: outside services call it without the owner
            # login, so the task's own key guards it (scheduler/hooks.py).
            await self.app(scope, receive, _response_sender(send, no_store=True, shell=False))
            return

        rooted = None
        if (scope["type"] == "http" and not path.startswith(("/gateway/", "/api/", "/via/"))
                and path not in _PROBES and not _public_shell(scope)):
            # A path an agent asks for at its endpoint host's root, where its
            # address's key can't reach (Muse Code's model list), is served
            # as that agent's own path (gateway/attribution.py root_path).
            # Reading these paths loads every agent's module, so what a page
            # asks for first, none of which is an agent's, does not wait for it.
            from openprogram.models.gateway.attribution import root_path, root_paths
            cache_info = getattr(root_paths, "cache_info", None)
            if cache_info is not None and not cache_info().currsize:
                await asyncio.to_thread(root_paths)
            rooted = root_path(scope)
            if rooted:
                path = str(scope.get("path") or "")

        if path.startswith("/gateway/"):
            # The model gateway (models/gateway): agent configs carry the
            # gateway key, which outlives this process's owner token. It is
            # accepted here and nowhere else; the owner token works too.
            # ``/gateway/agent/<id>/…`` names the agent calling it and is
            # served as the rest of the path (gateway/attribution.py).
            from openprogram.models.gateway.attribution import take_agent_path
            take_agent_path(scope)
            path = str(scope.get("path") or "")
            if path.startswith(GATEWAY_MCP_PATH) and (gateway_app is not None or headers.get("origin")):
                # an MCP server OpenProgram is signed in to, lent with its
                # token (gateway/mcp_forward.py): to agents, which send no
                # Origin, never to a web page or an app's window (magpie
                # mcpProxy); an agent is let in as on any gateway path
                await _http_response(send, 403, "request_origin_rejected")
                return
            if keyless_app or _rooted_agent(rooted, headers, scope) or _keyless_agent(headers, scope) \
                    or _gateway_image_file(scope) or _gateway_artifact(scope, headers) or shared_page \
                    or self._gateway_authenticated(headers, scope):
                if scope["type"] == "websocket":
                    await self.app(scope, receive, send)
                else:
                    await self.app(scope, receive, _response_sender(send, no_store=True, shell=False))
            elif scope["type"] == "websocket":
                await _websocket_response(send, 401, "authentication_required", scope)
            elif await _gateway_self_proof(scope, send, path):
                pass
            else:
                await _gateway_refusal(send, path)
            return

        if (scope["type"] == "http" and path == MCP_APP_FRAME_PATH
                and scope.get("method") in {"GET", "HEAD"}):
            # The MCP App frame is fetched by an iframe sandboxed without
            # allow-same-origin, so the request carries no owner cookie. The
            # page holds no data (the view arrives by postMessage) and sets
            # its own CSP, so it passes through untouched by the shell headers.
            await self.app(scope, receive, _response_sender(send, no_store=True, shell=False))
            return

        method = str(scope.get("method") or "GET").upper()
        is_public_interop = (
            (
                method in {"GET", "HEAD"}
                and (
                    path in {
                        "/.well-known/agent-card.json",
                        "/.well-known/agent.json",
                        "/.well-known/oauth-protected-resource",
                        "/.well-known/oauth-authorization-server",
                    }
                    or path.startswith("/.well-known/oauth-protected-resource/")
                )
            )
            or (method == "POST" and path in {"/oauth/register", "/oauth/token", "/oauth/revoke", "/api/mesh/pair/mutual"})
        )
        public = scope["type"] == "http" and (
            path in _PROBES
            or path.startswith("/api/approvals/callback/")
            or _is_public_saml_request(path, method)
            or is_public_interop
            or _public_shell(scope)
        )
        if public:
            is_probe = (
                path in _PROBES
                or path.startswith("/api/approvals/callback/")
                or _is_public_saml_request(path, method)
                or is_public_interop
            )
            if (path in {"/healthz/live", "/healthz/ready", "/readyz"} or path == "/oauth/register") and "authorization" in headers:
                try:
                    b_ok, b_tok = _bearer_token(headers)
                except OwnerAuthError:
                    b_ok, b_tok = False, ""
                if b_ok and b_tok:
                    if self.auth_state.verify_token(b_tok):
                        from openprogram.runtime.permissions.authority import local_owner_authority

                        state_dict = scope.setdefault("state", {})
                        if isinstance(state_dict, dict):
                            state_dict["authority"] = local_owner_authority()
                    elif b_tok.startswith("opk_"):
                        from openprogram.interfaces.server.rbac import get_api_key_store

                        k_auth = await asyncio.to_thread(get_api_key_store().authenticate, b_tok)
                        if k_auth is not None:
                            state_dict = scope.setdefault("state", {})
                            if isinstance(state_dict, dict):
                                state_dict["authority"] = k_auth
            await self.app(
                scope,
                receive,
                _response_sender(
                    send,
                    no_store=is_probe,
                    shell=not is_probe,
                    frameable=path.startswith("/docs/") and path.endswith(".raw.html"),
                ),
            )
            return

        try:
            bearer_provided, bearer_token = _bearer_token(headers)
        except OwnerAuthError:
            bearer_provided, bearer_token = True, ""
        if not bearer_provided and _openai_path(scope):
            try:
                api_key_hdr = _one_header(headers, "x-api-key")
                if api_key_hdr is not None:
                    bearer_provided, bearer_token = True, api_key_hdr
            except OwnerAuthError:
                bearer_provided, bearer_token = True, ""
        try:
            cookie = _cookie_value(headers, self.auth_state.cookie_name)
        except OwnerAuthError:
            cookie = None
        cookie_authenticated = cookie is not None and hmac.compare_digest(
            cookie, self.auth_state.cookie_value
        )
        device_id: str | None = None
        key_authority: dict[str, Any] | None = None
        if bearer_provided:
            bearer_authenticated = self.auth_state.verify_token(bearer_token)
            if not bearer_authenticated and bearer_token.startswith("opk_"):
                from openprogram.interfaces.server.rbac import get_api_key_store

                key_authority = await asyncio.to_thread(get_api_key_store().authenticate, bearer_token)
                bearer_authenticated = key_authority is not None
            if (
                not bearer_authenticated
                and bearer_token.count(".") == 2
                and not bearer_token.startswith("opm1.")
            ):
                _oidc_mod = sys.modules.get("openprogram.interfaces.server.oidc")
                _oidc_env = bool(
                    os.environ.get("OPENPROGRAM_OIDC_ISSUER", "").strip()
                    and os.environ.get("OPENPROGRAM_OIDC_AUDIENCE", "").strip()
                    and os.environ.get("OPENPROGRAM_OIDC_JWKS_URL", "").strip()
                )
                if _oidc_mod is not None or _oidc_env:
                    def _verify_oidc(tok: str):
                        from openprogram.interfaces.server.oidc import get_oidc_verifier

                        verifier = get_oidc_verifier()
                        return verifier.try_verify_jwt(tok) if verifier is not None else None

                    key_authority = await asyncio.to_thread(_verify_oidc, bearer_token)
                    bearer_authenticated = key_authority is not None
            if not bearer_authenticated and bearer_token.startswith("opsaml_"):
                from openprogram.interfaces.server.saml import get_saml_config_store

                key_authority = await asyncio.to_thread(
                    get_saml_config_store().verify_session_token, bearer_token
                )
                bearer_authenticated = key_authority is not None
            if not bearer_authenticated and bearer_token.startswith("op_mcp_at_"):
                from openprogram.state.protocols.oauth21 import get_oauth21_store

                req_scheme = str(scope.get("scheme") or "http").lower()
                if _peer_is_loopback(scope):
                    try:
                        fwd_proto = _one_header(headers, "x-forwarded-proto")
                    except OwnerAuthError:
                        fwd_proto = None
                    if fwd_proto and fwd_proto.lower() in {"http", "https"}:
                        req_scheme = fwd_proto.lower()
                req_scheme = "https" if req_scheme in {"https", "wss"} else "http"
                try:
                    req_host = _one_header(headers, "host") or f"{self.auth_state.bind_host}:{self.auth_state.port}"
                except OwnerAuthError:
                    req_host = f"{self.auth_state.bind_host}:{self.auth_state.port}"
                expected_res = f"{req_scheme}://{req_host.lower()}{path}"
                key_authority = await asyncio.to_thread(
                    get_oauth21_store().verify_access_token,
                    bearer_token,
                    expected_resource=expected_res,
                )
                bearer_authenticated = key_authority is not None
            if not bearer_authenticated and bearer_token.startswith("opm1."):
                from openprogram.state.mesh_state import get_mesh_state_store

                mstore = self.mesh_store if self.mesh_store is not None else get_mesh_state_store()
                mpeer = await asyncio.to_thread(mstore.verify_peer_token, bearer_token)
                if mpeer is not None:
                    key_authority = {
                        "speaker_kind": "mesh_peer",
                        "speaker_id": mpeer.node_id,
                        "speaker_display": f"peer:{mpeer.display_name}",
                        "principal_id": f"peer/{mpeer.node_id}",
                        "authority_tier": "paired",
                        "interaction": "api",
                        "role": "paired",
                        "scopes": ["mesh:peer"],
                        "workspace_id": "default",
                        "peer_node_id": mpeer.node_id,
                        "peer_mesh_id": mpeer.mesh_id,
                        "peer_permissions": list(mpeer.permissions),
                    }
                    bearer_authenticated = True
                if (
                    not bearer_authenticated
                    and scope.get("type") == "http"
                    and str(scope.get("method") or "").upper() == "POST"
                    and _peer_is_loopback(scope)
                ):
                    req_path = str(scope.get("path") or "")
                    if req_path.startswith("/api/mesh/nodes/"):
                        seg = req_path.split("/", 5)
                        target_nid = seg[4] if len(seg) == 6 else ""
                        if (
                            target_nid
                            and target_nid not in {".", ".."}
                            and seg[5].startswith("inference/proxy/")
                        ):
                            tpeer = await asyncio.to_thread(mstore.get_peer, target_nid)
                            if (
                                tpeer is not None
                                and not await asyncio.to_thread(mstore.is_revoked, target_nid)
                                and tpeer.status != "revoked"
                                and "inference_host" in tpeer.permissions
                                and tpeer.outbound_token
                                and hmac.compare_digest(bearer_token, tpeer.outbound_token)
                            ):
                                key_authority = {
                                    "speaker_kind": "local_p2p_inference",
                                    "speaker_id": target_nid,
                                    "speaker_display": f"local_p2p_inference:{target_nid}",
                                    "principal_id": f"local_p2p_inference/{target_nid}",
                                    "authority_tier": "scoped",
                                    "interaction": "api",
                                    "role": "scoped",
                                    "scopes": ["mesh:p2p_inference"],
                                    "workspace_id": "default",
                                    "target_node_id": target_nid,
                                }
                                bearer_authenticated = True
            if not bearer_authenticated:
                device_id = self.auth_state.devices.verify(bearer_token)
                bearer_authenticated = device_id is not None
        else:
            bearer_authenticated = False
            if not cookie_authenticated:
                try:
                    device_cookie = _cookie_value(headers, self.auth_state.device_cookie_name)
                except OwnerAuthError:
                    device_cookie = None
                device_id = self.auth_state.devices.verify(device_cookie, browser=True)
                cookie_authenticated = device_id is not None
        if (bearer_provided and not bearer_authenticated) or (
            not bearer_provided and not cookie_authenticated
        ):
            if not bearer_provided and (
                _is_sandbox_preview_token_request(scope, path, headers)
                or _is_visual_takeover_token_request(scope, path, headers)
            ):
                if scope["type"] == "websocket":
                    await self.app(scope, receive, send)
                else:
                    await self.app(
                        scope,
                        receive,
                        _response_sender(send, no_store=True, shell=False),
                    )
                return
            if scope["type"] == "websocket":
                await _websocket_response(send, 401, "authentication_required", scope)
            else:
                www_auth = None
                if path in {"/v1/mcp", "/api/mcp/http"} or path == "/a2a" or path.startswith("/a2a/"):
                    from openprogram.interfaces.mcp_server.oauth21 import build_www_authenticate_header

                    req_scheme = str(scope.get("scheme") or "http").lower()
                    if _peer_is_loopback(scope):
                        try:
                            fwd_proto = _one_header(headers, "x-forwarded-proto")
                        except OwnerAuthError:
                            fwd_proto = None
                        if fwd_proto and fwd_proto.lower() in {"http", "https"}:
                            req_scheme = fwd_proto.lower()
                    req_scheme = "https" if req_scheme in {"https", "wss"} else "http"
                    try:
                        req_host = _one_header(headers, "host") or f"{self.auth_state.bind_host}:{self.auth_state.port}"
                    except OwnerAuthError:
                        req_host = f"{self.auth_state.bind_host}:{self.auth_state.port}"
                    www_auth = build_www_authenticate_header(
                        f"{req_scheme}://{req_host.lower()}",
                        "/a2a" if path.startswith("/a2a") else path,
                        scope="a2a:invoke" if path.startswith("/a2a") else "mcp:invoke",
                    )
                await _http_response(
                    send,
                    401,
                    "authentication_required",
                    openai=_openai_path(scope),
                    www_authenticate=www_auth,
                )
            return

        using_cookie = not bearer_provided
        origin_required = scope["type"] == "websocket" or (
            scope.get("method") not in _SAFE_METHODS
        )
        if using_cookie and origin_required and origin is None:
            if scope["type"] == "websocket":
                await _websocket_response(send, 403, "request_origin_rejected", scope)
            else:
                await _http_response(send, 403, "request_origin_rejected",
                                     openai=_openai_path(scope))
            return

        authority = key_authority
        if authority is None:
            authority = self.auth_state.authority if device_id is None else self.auth_state.device_authority(device_id)
        if authority is None:
            if scope["type"] == "websocket":
                await _websocket_response(send, 401, "authentication_required", scope)
            else:
                await _http_response(send, 401, "authentication_required", openai=_openai_path(scope))
            return

        if scope["type"] == "http" and path == "/api/auth/session":
            if scope.get("method") != "GET":
                await _http_response(send, 400, "invalid_challenge")
                return
            await _empty_response(send, 204)
            return

        scope_state = scope.setdefault("state", {})
        if key_authority is not None:
            from openprogram.state.authority import authority_has_scope

            if path == "/api/auth/pairings" or path.startswith("/api/auth/pairings/"):
                await _http_response(send, 403, "api_key_scope_denied")
                return
            if key_authority.get("speaker_kind") == "mesh_peer":
                if not (path == "/api/mesh" or path.startswith("/api/mesh/") or path == "/api/auth/session"):
                    if scope["type"] == "websocket":
                        await _websocket_response(send, 403, "peer_scope_denied", scope)
                    else:
                        await _http_response(send, 403, "peer_scope_denied")
                    return
            if scope["type"] == "websocket":
                if key_authority.get("speaker_kind") != "mesh_peer" and not authority_has_scope(
                    key_authority, "ws:connect"
                ):
                    await _websocket_response(send, 403, "api_key_ws_forbidden", scope)
                    return
            elif scope["type"] == "http":
                _ALLOWED_PREFIXES = (
                    "/v1/",
                    "/a2a",
                    "/oauth/authorize",
                    "/api/mcp/http",
                    "/api/mcp/elicitations",
                    "/api/a2a/",
                    "/api/mesh/",
                    "/api/mesh",
                    "/api/auth/keys",
                    "/api/auth/session",
                    "/api/auth/saml/",
                    "/api/approvals",
                    "/api/analytics",
                    "/api/compliance",
                    "/api/audit/",
                    "/api/events/stream",
                    "/api/execution",
                    "/api/executions",
                    "/api/orgs",
                    "/api/projects",
                    "/api/scim/v2/",
                    "/api/secrets",
                    "/api/identity/dlp",
                    "/api/security/",
                    "/api/mcp/pins",
                    "/api/identity/provider-pools",
                    "/api/identity/quotas",
                    "/api/policies",
                    "/api/sandboxes",
                    "/api/sandbox-images",
                    "/api/visual-sessions",
                    "/api/sessions",
                    "/api/code/",
                    "/api/pr-watchdog",
                    "/api/forge",
                    "/api/workspaces",
                    "/api/workflows",
                    "/api/swarms",
                    "/api/evals",
                    "/api/playbooks",
                    "/api/webhooks",
                    "/api/triggers",
                    "/api/usage",
                    "/api/routing/",
                    "/api/metrics",
                    "/metrics",
                    "/api/system/reload",
                    "/api/system/workers",
                    "/api/system/events/catalog",
                    "/api/system/contracts/",
                )
                wildcard = "*" in (key_authority.get("scopes") or ())
                if not wildcard and not any(path == p or path.startswith(p) for p in _ALLOWED_PREFIXES):
                    await _http_response(send, 403, "api_key_scope_denied", openai=_openai_path(scope))
                    return
        scope_state["authority"] = authority
        scope_state["device_id"] = device_id
        sender = _response_sender(send, no_store=scope["type"] == "http", shell=False)
        from openprogram.interfaces.server.rbac import request_usage_scope

        with request_usage_scope(scope):
            if device_id is not None or key_authority is None and scope["type"] == "websocket":
                await self._until_revoked(scope, receive, sender, device_id)
                return
            await self.app(scope, receive, sender)

    def _gateway_authenticated(self, headers: dict[str, list[str]], scope=None) -> bool:
        """A gateway request with the gateway key (or an agent's own,
        ``keys.token_for``), the owner token or a paired device's credential,
        as ``Authorization: Bearer``,
        ``x-api-key``, or, as Google's API takes it, ``x-goog-api-key`` or
        ``?key=`` on a Gemini path. A URL is logged and kept in history, so
        ``?key=`` takes a gateway key only, never the owner token."""
        from openprogram.models.gateway.attribution import PATH_KEY_STATE
        from openprogram.models.gateway.keys import verify_gateway_key

        if scope is not None and (scope.get("state") or {}).get(PATH_KEY_STATE):
            # the agent's own key in its address (gateway/attribution.py):
            # whatever bearer it sends (Claude Science's Claude sign-in) is
            # neither checked nor passed on
            return True
        presented: list[str] = []
        try:
            provided, token = _bearer_token(headers)
            if provided and token:
                presented.append(token)
            for name in ("x-api-key", "x-goog-api-key"):
                api_key = _one_header(headers, name)
                if api_key:
                    presented.append(api_key)
        except OwnerAuthError:
            return False
        # a paired device's credential too: a paired computer is already this
        # computer's owner, and uses its gateway as a remote OpenProgram
        # provider (models/gateway/remote_openprogram.py)
        if any(verify_gateway_key(value) or self.auth_state.verify_bearer(value) for value in presented):
            return True
        if scope is not None and str(scope.get("path") or "").startswith("/gateway/gemini/"):
            from urllib.parse import parse_qs
            query = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
            return any(verify_gateway_key(value) for value in query.get("key", [])[:1])
        return False

    async def _until_revoked(self, scope, receive, send, device_id: str | None) -> None:
        """Run a paired device's WebSocket or request; revoking the device ends it. The owner's WebSocket
        (``device_id`` None) ends when the owner token is replaced.

        An event stream lasts as long as a WebSocket. Only an answer in parts
        is cut short: the answer of the request that revokes its own device is
        still sent.
        """
        socket = scope["type"] == "websocket"
        started = False
        revoked = False
        waiting: set[asyncio.Timeout] = set()
        loop = asyncio.get_running_loop()

        async def sender(message):
            nonlocal started
            if not socket and revoked and message.get("more_body"):
                raise OSError("the device was revoked")  # As for a client that went away.
            started = True
            await send(message)

        def revoke() -> None:
            nonlocal revoked
            revoked = True
            for wait in waiting:
                wait.reschedule(loop.time())

        if device_id is None:
            unwatch = self.auth_state.watch_token(
                lambda: loop.call_soon_threadsafe(loop.call_later, _RENEW_SECONDS, revoke))
        else:
            unwatch = self.auth_state.devices.watch(device_id, lambda: loop.call_soon_threadsafe(revoke))

        async def guarded_receive():
            # ``receive`` is awaited here, not in a task of its own: a message
            # that is there comes without a pause, which is how
            # ``Request.is_disconnected`` asks, and a caller that gives up
            # leaves nothing behind.
            if not revoked:
                wait = asyncio.timeout(None)
                try:
                    async with wait:
                        waiting.add(wait)
                        try:
                            return await receive()
                        finally:
                            waiting.discard(wait)
                except TimeoutError:
                    if not revoked:
                        raise
            if not socket:
                return {"type": "http.disconnect"}
            try:
                await send({"type": "websocket.close", "code": 4401})
            except Exception:
                # The socket may already be gone; the disconnect below ends it either way.
                _log.debug("close frame for a revoked device not sent", exc_info=True)
            return {"type": "websocket.disconnect", "code": 4401}

        try:
            try:
                await self.app(scope, guarded_receive, sender)
            except Exception:
                if socket or not revoked:
                    raise
                _log.debug("a revoked device's request ended", exc_info=True)
            if not socket and not started and revoked:
                await _http_response(send, 401, "authentication_required")
        finally:
            unwatch()

    async def _challenge(self, scope, send) -> None:
        failed = scope.get("method") != "GET"
        try:
            pairs = parse_qsl(
                (scope.get("query_string") or b"").decode("ascii"),
                keep_blank_values=True,
                strict_parsing=True,
                max_num_fields=3,
            )
        except (UnicodeDecodeError, ValueError):
            pairs = []
            failed = True
        values: dict[str, str] = {}
        for key, value in pairs:
            if key in values:
                failed = True
            values[key] = value
        if not failed and {"nonce", "device"} <= set(values) <= {"nonce", "device", "at"}:
            await self._device_challenge(send, values["device"], values["nonce"], values.get("at"))
            return
        if set(values) not in ({"nonce"}, {"nonce", "revision"}):
            failed = True
        revision = values.get("revision", "")
        if revision:
            from openprogram.interfaces.server.routes.settings.system import _head_sha

            if not hmac.compare_digest(revision, _head_sha()):
                failed = True
        try:
            proof = create_owner_challenge_proof(
                token=self.auth_state.token,
                nonce=values.get("nonce", ""),
                revision=revision,
            )
        except OwnerAuthError:
            failed = True
            proof = ""
        if failed:
            await _http_response(send, 400, "invalid_challenge")
            return
        await _json_response(send, {"proof": proof})

    async def _device_challenge(self, send, device: str, nonce: str, at: str | None) -> None:
        """Prove this server to a paired device before it sends its credential.

        A device that names the address it asks at (``at``) is answered only at
        one of this computer's: another one may be passing the question on."""
        if at is not None:
            doors = await asyncio.to_thread(_device_doors)
            if not await asyncio.to_thread(doors.is_here, at):
                await _http_response(send, 421, "not_this_address")
                return
        try:
            proven = self.auth_state.devices.prove(device, nonce, at or "")
        except OwnerAuthError:
            await _http_response(send, 400, "invalid_challenge")
            return
        if proven is None:
            await _http_response(send, 401, "authentication_required")
            return
        state, proof = proven
        await _json_response(send, {"device": state, "proof": proof})

    async def _door(self, scope, receive, send, headers: dict[str, list[str]], origin: str | None, path: str) -> None:
        """Answer a device that has no credential here but may be one of the owner's (``device_doors``)."""
        from openprogram.interfaces.server.ws_protocol import REMOTE_HOP_HEADER

        if REMOTE_HOP_HEADER in headers:
            await _http_response(send, 403, "passage_not_served")
            return
        doors = await asyncio.to_thread(_device_doors)
        answer, limit = doors.DOORS[path]
        body = await _read_small_body(receive, limit)
        # No page asks here: a browser holds no key.
        if scope.get("method") != "POST" or origin is not None or body is None:
            await _http_response(send, 400, "invalid_request")
            return
        try:
            async with self._doors:
                said = await asyncio.to_thread(lambda: answer(_strict_json(body), self.auth_state.devices))
        except doors.Refused as refused:
            await _json_response(send, refused.said, refused.status)
            return
        await _json_response(send, said)

    async def _pair(
        self,
        scope,
        receive,
        send,
        headers: dict[str, list[str]],
        request_origin: str,
        origin: str | None,
    ) -> None:
        """Redeem a pairing code for a device credential.

        A browser (it sends ``Origin``) receives the credential as an
        HttpOnly cookie; a native client receives it in the body. A browser
        that is paired already stays the device it is and gets its cookie again.
        """
        failed = scope.get("method") != "POST"
        try:
            if _one_header(headers, "authorization") is not None:
                failed = True
            if (_one_header(headers, "content-type") or "").split(";", 1)[0].strip().lower() != "application/json":
                failed = True
        except OwnerAuthError:
            failed = True
        # Only names the device. Not read with _one_header: every real browser's
        # User-Agent has a comma ("KHTML, like Gecko"), which that refuses.
        user_agent = (headers.get("user-agent") or [None])[0]
        body = await _read_small_body(receive, 512)
        payload = None if body is None else _strict_json(body)
        if not isinstance(payload, dict) or "code" not in payload \
                or not set(payload) <= {"code", "label"} \
                or not isinstance(payload.get("label", ""), str):
            failed = True
        redeemed = None
        if not failed:
            devices = self.auth_state.devices
            hint = payload.get("label") or label_from_user_agent(user_agent)
            try:
                held = _cookie_value(headers, self.auth_state.device_cookie_name) if origin is not None else None
            except OwnerAuthError:
                held = None
            if devices.verify(held, browser=True) is None:
                redeemed = devices.redeem(payload["code"], label_hint=hint, browser=origin is not None)
            elif devices.spend(payload["code"]):
                redeemed = None, held
        if redeemed is None:
            await _http_response(send, 401, "pairing_rejected")
            return
        device, credential = redeemed
        if origin is None:
            host = await asyncio.to_thread(_this_computer)
            # The name lets the phone app list this computer by name, not by address. By ``host`` it
            # finds the entry of a computer it was paired with before.
            await _json_response(send, {
                "device_id": device.id, "token": credential, "name": host["name"] or "OpenProgram", "host": host})
            return
        secure = request_origin.startswith("https://")
        # The browser keeps the cookie as long as it may (400 days); the
        # server forgets a device after thirty idle days on its own.
        cookie = (
            f"{self.auth_state.device_cookie_name}={credential}; Path=/; "
            "Max-Age=34560000; HttpOnly; SameSite=Strict"
            + ("; Secure" if secure else "")
        ).encode("ascii")
        await send(
            {
                "type": "http.response.start",
                "status": 204,
                "headers": [
                    (b"set-cookie", cookie),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    async def _bootstrap(
        self,
        scope,
        receive,
        send,
        headers: dict[str, list[str]],
        request_origin: str,
        origin: str | None,
    ) -> None:
        failed = False
        if scope.get("method") != "POST" or origin is None:
            failed = True
        try:
            if _one_header(headers, "authorization") is not None:
                failed = True
            content_type = (_one_header(headers, "content-type") or "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                failed = True
        except OwnerAuthError:
            failed = True

        body = bytearray()
        while True:
            message = await receive()
            if message.get("type") == "http.disconnect":
                failed = True
                break
            chunk = message.get("body") or b""
            if len(body) + len(chunk) > 256:
                failed = True
            elif not failed:
                body.extend(chunk)
            if not message.get("more_body"):
                break

        def pairs(values):
            result = {}
            for key, value in values:
                if key in result:
                    raise ValueError("duplicate key")
                result[key] = value
            return result

        try:
            payload = json.loads(bytes(body), object_pairs_hook=pairs)
        except (ValueError, UnicodeDecodeError):
            payload = None
        if not isinstance(payload, dict) or set(payload) != {"token"}:
            failed = True
        token = payload.get("token") if isinstance(payload, dict) else ""
        if not self.auth_state.verify_token(token):
            failed = True
        if failed:
            await _http_response(send, 401, "authentication_required")
            return

        secure = request_origin.startswith("https://")
        cookie = (
            f"{self.auth_state.cookie_name}={self.auth_state.cookie_value}; Path=/; "
            "HttpOnly; SameSite=Strict" + ("; Secure" if secure else "")
        ).encode("ascii")
        await send(
            {
                "type": "http.response.start",
                "status": 204,
                "headers": [
                    (b"set-cookie", cookie),
                    (b"cache-control", b"no-store"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b""})


def is_local_loopback_request(
    request,
    *,
    require_origin: bool = False,
    exact_origin: bool = False,
    require_same_origin_site: bool = False,
) -> bool:
    """Return True only for unproxied loopback requests matching origin policy."""
    client_host = getattr(getattr(request, "client", None), "host", "")
    if not is_loopback_host(client_host):
        return False
    headers = getattr(request, "headers", None) or {}
    if any(
        str(key).lower() == "forwarded" or str(key).lower().startswith("x-forwarded-")
        for key in headers
    ):
        return False
    url_host = getattr(getattr(request, "url", None), "hostname", "") or ""
    if url_host and not is_loopback_host(url_host):
        return False
    origin = str(headers.get("origin") or "").strip()
    if require_origin:
        try:
            parsed = urlsplit(origin)
        except ValueError:
            return False
        if parsed.scheme not in {"http", "https"} or not is_loopback_host(parsed.hostname or ""):
            return False
    elif exact_origin:
        if origin and origin != str(getattr(request, "base_url", "")).rstrip("/"):
            return False
    elif require_same_origin_site:
        if origin:
            host = str(headers.get("host") or "").strip().lower()
            site = str(headers.get("sec-fetch-site") or "").strip().lower()
            try:
                origin_netloc = urlsplit(origin).netloc.lower()
            except ValueError:
                return False
            if not origin_netloc or origin_netloc != host or site not in ("same-origin", "none"):
                return False
    elif origin:
        try:
            origin_host = urlsplit(origin).hostname or ""
        except ValueError:
            return False
        if not is_loopback_host(origin_host):
            return False
    return True


def require_local_owner_request(
    request,
    *,
    require_origin: bool = False,
    exact_origin: bool = False,
    message: str = "Local owner required.",
) -> None:
    """Verify both authenticated owner authority and local loopback origin."""
    from openprogram.interfaces.server.routes.self_updates import require_owner
    from openprogram.operations.self_update.control.projection import ProjectionAccessError

    require_owner(request)
    if not is_local_loopback_request(
        request,
        require_origin=require_origin,
        exact_origin=exact_origin,
    ):
        raise ProjectionAccessError(message)


__all__ = [
    "OwnerAuthMiddleware",
    "OwnerAuthState",
    "is_local_loopback_request",
    "renewed_token",
    "require_local_owner_request",
]
