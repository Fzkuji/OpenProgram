"""File-backed ``TokenStorage`` for the MCP SDK's ``OAuthClientProvider``,
plus the provider subclass that makes the stored state survive restarts.

The SDK calls into the storage object for two pieces of state:

  * Tokens (``OAuthToken``) — the access/refresh tokens themselves.
  * Client info (``OAuthClientInformationFull``) — the client the server
    registered (RFC 7591), or the one the user registered with its maker.

On top of the protocol we persist what the SDK forgets across
processes but needs for a *silent* reconnect:

  * ``expires_at`` — absolute expiry timestamp. ``OAuthToken`` only
    carries the relative ``expires_in``, so a freshly-started process
    can't tell an expired access token from a live one.
  * ``discovery`` — authorization-server metadata (token endpoint,
    protected-resource metadata). The SDK only discovers these inside
    its 401 handler; a cold-start refresh without them POSTs to the
    wrong ``/token`` fallback URL and fails.
  * ``made_for`` — the server's address and the client the sign-in was made
    with. A sign-in made for another address or client is dropped
    (:meth:`FileTokenStorage.keep_only_for`), never sent there.
  * ``former`` — the sign-in in use before the one that is under way
    (:meth:`FileTokenStorage.set_aside`). It goes when the new one is finished
    and comes back when that one is cancelled or refused. One for an address
    or client that the configuration changes stays until the change is saved.

Everything lives in ``<state>/mcp_tokens/<server_name>.json`` so
user-visible state (config file in the same state dir) and runtime
data stay near each other. Permissions are tightened to ``0600``
since the file holds a bearer token.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import json
import re
import threading
import time
import urllib.parse
from contextlib import asynccontextmanager
from dataclasses import fields
from pathlib import Path
from typing import Awaitable, Callable, Optional

import httpx
from mcp.client.auth import OAuthClientProvider, OAuthTokenError, TokenStorage
from mcp.client.auth.oauth2 import OAuthContext
from mcp.client.auth.utils import extract_scope_from_www_auth
from mcp.shared.auth import (
    OAuthClientInformationFull,
    OAuthMetadata,
    OAuthToken,
    ProtectedResourceMetadata,
)

from .authorization_servers import metadata_answer, takes_resource
from .config import MCPServerConfig, get_tokens_dir
from .disclosure import http_status

_log = logging.getLogger(__name__)


PROACTIVE_REFRESH_MARGIN_S = 300.0


class SignInEnded(OAuthTokenError):
    """The sign-in in the browser gave no authorization; the user has to start it again."""

    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        if isinstance(cause, TimeoutError):
            self.shown_reason = "the sign-in was not finished in time"
        elif isinstance(cause, OSError):
            self.shown_reason = "the local port for the sign-in's answer is in use"
        else:
            self.shown_reason = "the sign-in was refused"


class SignInNeeded(OAuthTokenError):
    """The server accepts no stored sign-in, and nobody connects it at this moment."""

    shown_reason = "a sign-in in the browser is needed"


class RenewalPutOff(Exception):
    """The token endpoint cannot renew the sign-in at this moment (429, 5xx).

    A connection failure, not an ``OAuthTokenError``: the stored sign-in is
    valid and the supervisor connects again later.
    """

    def __init__(self, status: int) -> None:
        super().__init__(f"token refresh put off: {status}")
        self.shown_reason = f"the sign-in cannot be renewed now: {http_status(status)}"


class ClientRefused(OAuthTokenError):
    """The authorization server took the sign-in and refused the client or its request."""

    #: Error codes that speak of the client itself.
    _CLIENT = frozenset({"invalid_client", "unauthorized_client", "invalid_client_id", "bad_client_secret"})
    _REDIRECT = frozenset({"redirect_uri_mismatch", "bad_redirect_uri"})

    def __init__(self, code: str) -> None:
        super().__init__(f"token request refused: {code}")
        if code in self._CLIENT:
            self.shown_reason = "the client ID or client secret was not accepted"
        elif code in self._REDIRECT:
            self.shown_reason = "the redirect address is not the one registered with the client"
        else:
            self.shown_reason = f"the sign-in was not accepted ({code})"


def sign_in_identity(config: MCPServerConfig) -> tuple[str, str]:
    """The address and the client a sign-in of this entry belongs to. A client
    the server registered itself also knows one redirect address."""
    settings = config.oauth
    client = pinned = ""
    if settings is not None:
        client = str(settings.client_id or "").strip()
        pinned = f"{settings.redirect_host}:{settings.redirect_port}" if settings.redirect_port else ""
    return config.url.partition("#")[0].rstrip("/"), client or f"registered {pinned}".strip()


def _refused_code(status: int, body: object) -> str | None:
    """The error code of a token answer; Slack sends one with status 200."""
    if not isinstance(body, dict) or (status == 200 and body.get("ok") is not False):
        return None
    code = body.get("error")
    return code if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,60}", code) else None


class _NonClosingTransport(httpx.BaseTransport):
    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        return self._inner.handle_request(request)

    def close(self) -> None:
        return None


def token_fingerprint_of(data: dict | None) -> Optional[str]:
    """Stable short fingerprint of the stored access/refresh token pair."""
    tok = data.get("tokens") if isinstance(data, dict) else None
    if not isinstance(tok, dict):
        return None
    raw = f"{tok.get('access_token') or ''}\0{tok.get('refresh_token') or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


class FileTokenStorage(TokenStorage):
    """One file per MCP server, holding tokens + (optional) client info.

    Reads are cheap (small JSON), so we don't bother caching in memory —
    the SDK calls these rarely (on auth + on each refresh).
    """

    def __init__(self, server_name: str) -> None:
        self._path: Path = get_tokens_dir() / f"{_sanitize(server_name)}.json"

    # -- TokenStorage protocol ---------------------------------------
    async def get_tokens(self) -> Optional[OAuthToken]:
        data = self._read()
        tok = data.get("tokens") if data else None
        if not isinstance(tok, dict):
            return None
        try:
            return OAuthToken.model_validate(tok)
        except Exception:  # noqa: BLE001 — corrupt file → treat as no tokens
            return None

    async def set_tokens(self, tokens: OAuthToken) -> None:
        def update(data: dict) -> None:
            former = data.get("former")
            if not isinstance(former, dict) or former.get("made_for") == data.get("made_for"):
                data.pop("former", None)
            data.pop("reauth_needed", None)
            data["tokens"] = tokens.model_dump(mode="json", exclude_none=True)
            # ``expires_in`` is relative; persist the absolute expiry.
            if tokens.expires_in is not None:
                data["expires_at"] = time.time() + int(tokens.expires_in)
            else:
                data.pop("expires_at", None)

        self._update(update)

    async def get_client_info(self) -> Optional[OAuthClientInformationFull]:
        data = self._read()
        info = data.get("client_info") if data else None
        if not isinstance(info, dict):
            return None
        try:
            return OAuthClientInformationFull.model_validate(info)
        except Exception:  # noqa: BLE001
            return None

    async def set_client_info(self, client_info: OAuthClientInformationFull) -> None:
        def update(data: dict) -> None:
            data["client_info"] = client_info.model_dump(mode="json", exclude_none=True)

        self._update(update)

    # -- restart-survival extras (not part of the SDK protocol) ------
    def expires_at(self) -> Optional[float]:
        """Absolute expiry timestamp of the stored access token."""
        data = self._read()
        v = data.get("expires_at") if data else None
        return float(v) if isinstance(v, (int, float)) else None

    def token_fingerprint(self) -> Optional[str]:
        """Short fingerprint of the currently stored access/refresh token pair."""
        return token_fingerprint_of(self._read())

    def reauth_needed(self, token_fp: str | None = None) -> Optional[str]:
        """Return the stored re-auth reason when the current token pair is marked dead."""
        data = self._read()
        if not isinstance(data, dict):
            return None
        fp = token_fp if token_fp is not None else token_fingerprint_of(data)
        if not fp:
            return None
        rec = data.get("reauth_needed")
        if isinstance(rec, dict) and rec.get("fingerprint") == fp:
            return str(rec.get("reason") or SignInNeeded.shown_reason)
        return None

    def _mark_reauth_needed_unlocked(self, token_fp: str, *, reason: str | None = None) -> bool:
        if not token_fp:
            return False
        data = self._read()
        if not isinstance(data, dict) or token_fingerprint_of(data) != token_fp:
            return False
        recorded = False

        def update(cur: dict) -> None:
            nonlocal recorded
            if token_fingerprint_of(cur) != token_fp:
                return
            cur["reauth_needed"] = {
                "fingerprint": token_fp,
                "reason": str(reason or SignInNeeded.shown_reason),
            }
            recorded = True

        self._update(update)
        return recorded

    def mark_reauth_needed(self, token_fp: str, *, reason: str | None = None) -> bool:
        """Persist that ``token_fp`` failed unattended renewal until tokens change or user re-auths."""
        with _server_refresh_lock(self._path.stem):
            return self._mark_reauth_needed_unlocked(token_fp, reason=reason)

    def clear_reauth_needed(self) -> bool:
        """Clear any persisted ``reauth_needed`` marker."""
        cleared = False

        def update(cur: dict) -> None:
            nonlocal cleared
            if "reauth_needed" in cur:
                cur.pop("reauth_needed", None)
                cleared = True

        with _server_refresh_lock(self._path.stem):
            if "reauth_needed" in (self._read() or {}):
                self._update(update)
        return cleared

    def needs_proactive_refresh(
        self,
        *,
        margin_s: float = PROACTIVE_REFRESH_MARGIN_S,
        now: float | None = None,
    ) -> bool:
        """Return True when stored tokens have a refresh_token and expire within ``margin_s``."""
        data = self._read()
        if not data:
            return False
        fp = token_fingerprint_of(data)
        rec = data.get("reauth_needed")
        if fp and isinstance(rec, dict) and rec.get("fingerprint") == fp:
            return False
        tok = data.get("tokens")
        exp = data.get("expires_at")
        if not isinstance(tok, dict) or not str(tok.get("refresh_token") or "").strip():
            return False
        if not isinstance(exp, (int, float)):
            return False
        cur = time.time() if now is None else float(now)
        return (float(exp) - cur) <= max(0.0, float(margin_s))

    def stored_redirect_port(self) -> Optional[int]:
        """Loopback port of the redirect_uri this client was registered
        with. Reusing it across restarts keeps our authorization
        requests consistent with the dynamic client registration —
        strict servers reject a redirect_uri the client never
        registered.
        """
        data = self._read()
        info = data.get("client_info") if data else None
        uris = info.get("redirect_uris") if isinstance(info, dict) else None
        for u in uris or []:
            parsed = urllib.parse.urlparse(str(u))
            if parsed.hostname in ("127.0.0.1", "localhost") and parsed.port:
                return parsed.port
        return None

    def keep_only_for(self, address: str, client: str) -> bool:
        """Drop the stored sign-in when it was made for another ``address`` or
        ``client``; whether it was. One that does not say is taken as made for
        these: it was stored before that was recorded. One that
        :meth:`set_aside` kept and that was made for these takes its place."""
        made_for = {"address": address, "client": client}
        dropped = False

        def update(data: dict) -> None:
            nonlocal dropped
            if data.get("made_for") not in (None, made_for):
                dropped, former = "tokens" in data, data.get("former")
                data.clear()
                if isinstance(former, dict) and former.get("made_for") == made_for:
                    data.update(former)
            data["made_for"] = made_for

        with _server_refresh_lock(self._path.stem):
            if (self._read() or {}).get("made_for") != made_for:
                self._update(update)
        return dropped

    def set_aside(self, address: str, client: str, *, moved_to: tuple[str, str] | None = None) -> None:
        """Begin a new sign-in and keep the present one, made for ``address`` and
        ``client``, until the new one is finished (:meth:`put_back`). While a new
        one is under way already, the one kept for it stays kept.

        ``moved_to`` is the address and client the server gets now. When that
        change is not saved, :meth:`keep_only_for` takes up the kept one."""
        def update(data: dict) -> None:
            former, configured = data.get("former"), {"address": address, "client": client}
            if "tokens" in data and not (isinstance(former, dict) and former.get("made_for") == configured):
                former = {**data, "made_for": data.get("made_for") or configured}
                former.pop("former", None)
            data.clear()
            data["former"] = former
            if moved_to is not None:
                data["made_for"] = {"address": moved_to[0], "client": moved_to[1]}

        with _server_refresh_lock(self._path.stem):
            if self.has_tokens() or self.has_former():
                self._update(update)

    def put_back(self) -> None:
        """Take up the sign-in :meth:`set_aside` kept, when no new one was finished."""
        def update(data: dict) -> None:
            former = data.get("former")
            if isinstance(former, dict) and "tokens" not in data:
                data.clear()
                data.update(former)

        with _server_refresh_lock(self._path.stem):
            if "former" in (self._read() or {}):
                self._update(update)

    def has_former(self) -> bool:
        """Whether :meth:`set_aside` keeps a sign-in for one that is under way."""
        return isinstance((self._read() or {}).get("former"), dict)

    def forget_former(self) -> None:
        with _server_refresh_lock(self._path.stem):
            if "former" in (self._read() or {}):
                self._update(lambda data: data.pop("former", None))

    @asynccontextmanager
    async def renewing(self):
        """Hold the lock under which this sign-in is renewed: a server that
        rotates refresh tokens takes each of them once. The holder reads the
        file after it has the lock, since another renewal may have ended."""
        lock = _server_refresh_lock(self._path.stem)
        # Tried again, not waited for in a thread: a cancelled wait would leave the lock held.
        while not lock.acquire(blocking=False):  # noqa: ASYNC110 - a thread may hold it, and sets no event
            await asyncio.sleep(0.05)
        try:
            yield
        finally:
            lock.release()

    def stored(self) -> dict:
        """What the file holds, decrypted; empty for none or an unreadable one."""
        return self._read() or {}

    def stored_access(self) -> Optional[str]:
        tokens = self.stored().get("tokens")
        return tokens.get("access_token") if isinstance(tokens, dict) else None

    def set_discovery(self, discovery: dict) -> None:
        """Persist OAuth discovery state (token endpoint et al.)."""
        self._update(lambda data: data.__setitem__("discovery", discovery))

    def get_discovery(self) -> Optional[dict]:
        data = self._read()
        disc = data.get("discovery") if data else None
        return disc if isinstance(disc, dict) else None

    # -- helpers used by webui management ----------------------------
    def path(self) -> Path:
        return self._path

    def has_tokens(self) -> bool:
        data = self._read()
        return bool(data and isinstance(data.get("tokens"), dict))

    def clear(self) -> bool:
        """Delete the file. Returns True iff something was removed."""
        from openprogram.state.files.private import _private_unlink

        # A renewal under way would write its tokens after the deletion.
        with _server_refresh_lock(self._path.stem):
            return _private_unlink(self._path, root=self._path.parent.parent)

    # -- internals ----------------------------------------------------
    @staticmethod
    def _decode_bytes(raw: bytes | str, *, state_dir: Path) -> Optional[dict]:
        from openprogram.state.secrets.envelope import decrypt_bytes, is_envelope

        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
        parsed = json.loads(text)
        if isinstance(parsed, dict) and is_envelope(parsed):
            parsed = json.loads(decrypt_bytes(parsed, state_dir=state_dir).decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None

    @staticmethod
    def _encode_bytes(data: dict, *, state_dir: Path) -> bytes:
        from openprogram.state.secrets.envelope import encrypt_bytes, encrypt_secrets_enabled

        plain = json.dumps(data, indent=2, ensure_ascii=False).encode("utf-8")
        if encrypt_secrets_enabled():
            env = encrypt_bytes(plain, state_dir=state_dir)
            return json.dumps(env, indent=2, ensure_ascii=False).encode("utf-8")
        return plain

    def _read(self) -> Optional[dict]:
        from openprogram.state.secrets.envelope import EnvelopeDecryptionError
        from openprogram.state.paths import get_state_dir

        try:
            return self._decode_bytes(self._path.read_bytes(), state_dir=get_state_dir())
        except FileNotFoundError:
            return None
        except EnvelopeDecryptionError:
            _log.warning("failed decrypting MCP token storage at %s", self._path, exc_info=True)
            return None
        except Exception:  # noqa: BLE001 — keep going on corrupt JSON
            return None

    def _update(self, mutator) -> None:
        from openprogram.state.secrets.envelope import EnvelopeDecryptionError
        from openprogram.state.files.private import _private_atomic_update
        from openprogram.state.paths import get_state_dir

        root = get_state_dir()
        root.mkdir(parents=True, exist_ok=True)

        def update(raw: bytes | None) -> bytes:
            try:
                data = (self._decode_bytes(raw, state_dir=root) or {}) if raw is not None else {}
            except EnvelopeDecryptionError:
                raise
            except (UnicodeDecodeError, ValueError):
                data = {}
            mutator(data)
            return self._encode_bytes(data, state_dir=root)

        _private_atomic_update(self._path, update, root=root)

    def _write(self, data: dict, *, expected_revision: str | None = None):
        from openprogram.state.files.private import _private_atomic_write
        from openprogram.state.paths import get_state_dir

        root = get_state_dir()
        root.mkdir(parents=True, exist_ok=True)
        payload = self._encode_bytes(data, state_dir=root)
        return _private_atomic_write(
            self._path,
            lambda handle: handle.write(payload),
            root=root,
            expected_revision=expected_revision,
        )


def _sanitize(name: str) -> str:
    return "".join(c if c.isalnum() or c in "_-." else "_" for c in name)


def _origin(request: httpx.Request) -> tuple[str, str, Optional[int]]:
    return request.url.scheme, request.url.host, request.url.port


class _Context(OAuthContext):
    """The SDK's flow state, minding what the authorization server accepts."""

    def should_include_resource_param(self, protocol_version: str | None = None) -> bool:
        return takes_resource(self.auth_server_url) and super().should_include_resource_param(protocol_version)

    def prepare_token_auth(self, data, headers=None):  # noqa: ANN001, ANN201 - the SDK's signature
        info = self.client_info
        offered = (self.oauth_metadata.token_endpoint_auth_methods_supported if self.oauth_metadata else None) or ()
        if (info is not None and info.client_secret and info.token_endpoint_auth_method == "client_secret_post"
                and "client_secret_basic" in offered and "client_secret_post" not in offered):
            info.token_endpoint_auth_method = "client_secret_basic"
        return super().prepare_token_auth(data, headers)


class PersistentOAuthProvider(OAuthClientProvider):
    """``OAuthClientProvider`` whose auth state survives process restarts.

    The stock provider (mcp<=1.27) has three gaps that together force a
    fresh browser consent on every reconnect once the access token has
    aged out:

    1. ``_initialize`` loads tokens from storage but never sets
       ``context.token_expiry_time`` — a stale access token therefore
       passes ``is_token_valid()``, gets sent, earns a 401, and the 401
       branch runs the FULL authorization flow (browser redirect). The
       refresh token is never tried on that path.
    2. Even with expiry known, a cold-start refresh POSTs to the
       ``<server>/token`` fallback because authorization-server
       metadata is only discovered inside the 401 branch — wrong URL
       for any server whose auth server is a separate host.
    3. A refresh response that omits ``refresh_token`` (allowed by
       RFC 6749 §6 — the old one stays valid) wipes the stored refresh
       token, so the *next* expiry forces a browser flow.

    The token file is the one source of truth: the gateway's MCP
    forwarding (``models/gateway/mcp/forward.py``) renews the same
    sign-in and may store a rotated refresh token, and so does the worker's
    periodic renewal (:func:`refresh_expiring_mcp_token`). Before each request
    the provider reloads its state when the stored tokens are no longer
    the ones it holds, and it renews under the lock all of them take
    (:meth:`FileTokenStorage.renewing`), so it never refreshes with a spent
    refresh token.

    ``send_elsewhere`` sends the flow's requests to another origin than the
    MCP server's (an authorization server on its own host), which the
    transport that carries this provider does not reach.

    The scope of ``client_metadata`` is what the sign-in asks for; the SDK by
    itself asks for every scope the server lists. ``sign_in_first`` is for a
    server that answers ``initialize`` and ``tools/list`` without a sign-in
    (Google's): an accepted request without a token starts the sign-in,
    which otherwise the first tool call would need.

    Requires the storage to be :class:`FileTokenStorage` (it always is
    — this provider is constructed in one place).
    """

    def __init__(
        self,
        *args,
        storage: FileTokenStorage,
        send_elsewhere: Callable[[httpx.Request], Awaitable[httpx.Response]] | None = None,
        sign_in_first: bool = False,
        **kwargs,
    ) -> None:
        super().__init__(*args, storage=storage, **kwargs)
        self.context = _Context(**{field.name: getattr(self.context, field.name) for field in fields(OAuthContext)})
        self._file_storage = storage
        self._send_elsewhere = send_elsewhere
        self._sign_in_first = sign_in_first
        self._scope = self.context.client_metadata.scope
        #: What the server said a refused request needs (``insufficient_scope``).
        self._further_scope: str | None = None

    def _stored_changed(self) -> bool:
        """Whether the token file holds other tokens than this provider."""
        stored = (self._file_storage._read() or {}).get("tokens")
        current = self.context.current_tokens
        if not isinstance(stored, dict) or current is None:
            return isinstance(stored, dict) != (current is not None)
        return (stored.get("access_token"), stored.get("refresh_token")) != (
            current.access_token,
            current.refresh_token,
        )

    async def _take_up_stored(self) -> None:
        """Load the stored sign-in, also again after another writer renewed it."""
        if not self._initialized or self._stored_changed():
            await self._initialize()

    def _must_renew(self) -> bool:
        return not self.context.is_token_valid() and self.context.can_refresh_token()

    def _is_elsewhere(self, outgoing: httpx.Request, request: httpx.Request) -> bool:
        return self._send_elsewhere is not None and _origin(outgoing) != _origin(request)

    async def _auth_flow(self, request: httpx.Request):
        async with self.context.lock:
            await self._take_up_stored()
            if self._must_renew():
                async with self._file_storage.renewing():
                    await self._take_up_stored()
                    if self._must_renew():
                        renewal = await self._refresh_token()
                        if self._is_elsewhere(renewal, request):
                            answer = await self._send_elsewhere(renewal)
                        else:
                            answer = yield renewal
                        await self._handle_refresh_response(answer)
        # With a refused renewal no token is held: the SDK's flow signs in anew.
        flow = super()._auth_flow(request)
        try:
            outgoing = await flow.__anext__()
            while True:
                if self._is_elsewhere(outgoing, request):
                    answer = await self._send_elsewhere(outgoing)
                else:
                    answer = yield outgoing
                if outgoing is request:
                    if answer.status_code == 403:
                        self._further_scope = extract_scope_from_www_auth(answer)
                    elif self._sign_in_first and answer.is_success and not self.context.is_token_valid():
                        answer = httpx.Response(401, request=request)
                else:
                    answer = metadata_answer(answer, self.context.auth_server_url)
                outgoing = await flow.asend(answer)
        except StopAsyncIteration:
            return
        finally:
            await flow.aclose()

    async def _initialize(self) -> None:
        await super()._initialize()
        # Gap 1: restore the absolute expiry so an expired token routes
        # into the SDK's pre-request refresh path instead of 401→browser.
        self.context.token_expiry_time = self._file_storage.expires_at()
        # Gap 2: restore discovery so that refresh POSTs to the real
        # token endpoint. Best-effort — a corrupt blob just degrades to
        # the SDK's fallback behaviour.
        disc = self._file_storage.get_discovery() or {}
        if self.context.oauth_metadata is None and disc.get("oauth_metadata"):
            try:
                self.context.oauth_metadata = OAuthMetadata.model_validate(
                    disc["oauth_metadata"]
                )
            except ValueError:
                # pydantic.ValidationError: a stale cached blob degrades to
                # the SDK's own discovery.
                _log.debug("cached MCP oauth_metadata invalid", exc_info=True)
        if self.context.protected_resource_metadata is None and disc.get(
            "protected_resource_metadata"
        ):
            try:
                self.context.protected_resource_metadata = (
                    ProtectedResourceMetadata.model_validate(
                        disc["protected_resource_metadata"]
                    )
                )
            except ValueError:
                # pydantic.ValidationError: a stale cached blob degrades to
                # the SDK's own discovery.
                _log.debug("cached MCP protected_resource_metadata invalid",
                           exc_info=True)
        if self.context.auth_server_url is None:
            url = disc.get("auth_server_url")
            if isinstance(url, str) and url:
                self.context.auth_server_url = url

    async def _perform_authorization_code_grant(self) -> tuple[str, str]:
        if self._scope:
            wanted = dict.fromkeys(f"{self._scope} {self._further_scope or ''}".split())
            self.context.client_metadata.scope = " ".join(wanted)
        return await super()._perform_authorization_code_grant()

    async def _handle_token_response(self, response: httpx.Response) -> None:
        try:
            body = json.loads(await response.aread())
        except ValueError:
            body = None
        if code := _refused_code(response.status_code, body):
            raise ClientRefused(code)
        await super()._handle_token_response(response)
        if self.context.client_info is not None:
            await self._file_storage.set_client_info(self.context.client_info)  # its method may have been settled
        self._persist_discovery()

    async def _handle_refresh_response(self, response: httpx.Response) -> bool:
        if response.status_code == 429 or response.status_code >= 500:
            raise RenewalPutOff(response.status_code)
        # Gap 3: hold on to the previous refresh token when the server
        # doesn't rotate it in the response.
        prior = self.context.current_tokens
        if response.status_code in (400, 401, 403):
            # Avoid the MCP SDK's noisy WARNING log on rejected refresh tokens;
            # clear in-memory tokens and let the caller transition cleanly to reauth.
            _log.debug("MCP OAuth refresh rejected with HTTP %s", response.status_code)
            self.context.clear_tokens()
            ok = False
        else:
            ok = await super()._handle_refresh_response(response)
        if not ok and prior is not None and self._file_storage.stored_access() not in (None, prior.access_token):
            # Another process renewed it with the same refresh token before this one.
            await self._initialize()
            return self.context.is_token_valid()
        current = self.context.current_tokens
        if (
            ok
            and prior is not None
            and prior.refresh_token
            and current is not None
            and not current.refresh_token
        ):
            current.refresh_token = prior.refresh_token
            await self.context.storage.set_tokens(current)
        return ok

    def _persist_discovery(self) -> None:
        ctx = self.context
        self._file_storage.set_discovery(
            {
                "oauth_metadata": (
                    ctx.oauth_metadata.model_dump(mode="json", exclude_none=True)
                    if ctx.oauth_metadata
                    else None
                ),
                "protected_resource_metadata": (
                    ctx.protected_resource_metadata.model_dump(
                        mode="json", exclude_none=True
                    )
                    if ctx.protected_resource_metadata
                    else None
                ),
                "auth_server_url": ctx.auth_server_url,
            }
        )


def _resolve_refresh_token_endpoint(data: dict) -> str | None:
    disc = data.get("discovery")
    if isinstance(disc, dict):
        meta = disc.get("oauth_metadata")
        if isinstance(meta, dict):
            ep = meta.get("token_endpoint")
            if isinstance(ep, str) and ep.strip():
                return ep.strip()
        auth_url = disc.get("auth_server_url")
        if isinstance(auth_url, str) and auth_url.strip():
            return auth_url.strip().rstrip("/") + "/token"
    cinfo = data.get("client_info")
    if isinstance(cinfo, dict):
        ep = cinfo.get("token_endpoint")
        if isinstance(ep, str) and ep.strip():
            return ep.strip()
    return None


_REFRESH_LOCKS_GUARD = threading.Lock()
_REFRESH_LOCKS: dict[str, threading.Lock] = {}


def _server_refresh_lock(server_name: str) -> threading.Lock:
    key = _sanitize(server_name)
    with _REFRESH_LOCKS_GUARD:
        lk = _REFRESH_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _REFRESH_LOCKS[key] = lk
        return lk


def refresh_expiring_mcp_token(
    server_name: str,
    *,
    margin_s: float = PROACTIVE_REFRESH_MARGIN_S,
    transport: httpx.BaseTransport | None = None,
    now: float | None = None,
    timeout_s: float = 15.0,
) -> dict[str, object]:
    """Proactively refresh a single MCP server's OAuth token when nearing expiry."""
    from openprogram.state.backend_adapter import (
        distributed_coordination_enabled,
        get_state_backend_adapter,
    )

    local_lock = _server_refresh_lock(server_name)
    lock_owner = f"mcp-refresh:{threading.get_ident()}"
    dist_name = f"mcp:oauth_refresh:{_sanitize(server_name)}"
    adapter = get_state_backend_adapter() if distributed_coordination_enabled() else None

    with local_lock:
        if adapter is not None:
            if not adapter.acquire(dist_name, owner=lock_owner, ttl_s=max(30.0, float(timeout_s) + 10.0)):
                return {"server": server_name, "refreshed": False, "reason": "lock_busy"}
        try:
            storage = FileTokenStorage(server_name)
            if storage.reauth_needed() is not None:
                return {"server": server_name, "refreshed": False, "reason": "needs_reauth"}
            if not storage.needs_proactive_refresh(margin_s=margin_s, now=now):
                return {"server": server_name, "refreshed": False, "reason": "not_expiring"}

            data = storage._read() or {}
            tok = data.get("tokens")
            if not isinstance(tok, dict) or not str(tok.get("refresh_token") or "").strip():
                return {"server": server_name, "refreshed": False, "reason": "missing_refresh_token"}
            refresh_tok = str(tok["refresh_token"]).strip()
            token_endpoint = _resolve_refresh_token_endpoint(data)
            if not token_endpoint:
                return {"server": server_name, "refreshed": False, "reason": "missing_token_endpoint"}

            form: dict[str, str] = {
                "grant_type": "refresh_token",
                "refresh_token": refresh_tok,
            }
            cinfo = data.get("client_info")
            headers = {"Accept": "application/json"}
            if isinstance(cinfo, dict):
                cid = str(cinfo.get("client_id") or "").strip()
                csec = str(cinfo.get("client_secret") or "").strip()
                if cid and csec and cinfo.get("token_endpoint_auth_method") == "client_secret_basic":
                    pair = f"{urllib.parse.quote(cid, safe='')}:{urllib.parse.quote(csec, safe='')}"
                    headers["Authorization"] = f"Basic {base64.b64encode(pair.encode()).decode()}"
                else:
                    if cid:
                        form["client_id"] = cid
                    if csec:
                        form["client_secret"] = csec

            if transport is None:
                # The token endpoint comes from the MCP server's OAuth metadata:
                # public https on 443 only, no redirects (mcp.oauth.refresh).
                from openprogram.host.security.safe_http import safe_client

                with safe_client("mcp.oauth.refresh", timeout=float(timeout_s)) as client:
                    resp = client.post(
                        token_endpoint,
                        data=form,
                        headers=headers,
                    )
            else:
                with httpx.Client(
                    timeout=float(timeout_s),
                    follow_redirects=False,
                    trust_env=False,
                    transport=_NonClosingTransport(transport),
                ) as client:
                    resp = client.post(
                        token_endpoint,
                        data=form,
                        headers=headers,
                    )
            if resp.status_code in (400, 401, 403):
                fp = token_fingerprint_of(data)
                if fp:
                    storage._mark_reauth_needed_unlocked(fp, reason=SignInNeeded.shown_reason)
                return {
                    "server": server_name,
                    "refreshed": False,
                    "reason": "needs_reauth",
                    "status_code": resp.status_code,
                }
            resp.raise_for_status()
            refreshed_body = resp.json() if resp.content else {}

            if not isinstance(refreshed_body, dict) or not str(refreshed_body.get("access_token") or "").strip():
                raise ValueError("OAuth refresh response omitted access_token")

            merged_tokens = dict(tok)
            merged_tokens.update(refreshed_body)
            if not str(merged_tokens.get("refresh_token") or "").strip():
                merged_tokens["refresh_token"] = refresh_tok
            cur_now = time.time() if now is None else float(now)

            def _apply_refresh(cur_data: dict) -> None:
                cur_data.pop("reauth_needed", None)
                cur_data["tokens"] = merged_tokens
                exp_in = merged_tokens.get("expires_in")
                if isinstance(exp_in, (int, float)) and not isinstance(exp_in, bool):
                    cur_data["expires_at"] = cur_now + int(exp_in)
                else:
                    cur_data.pop("expires_at", None)

            storage._update(_apply_refresh)
            return {
                "server": server_name,
                "refreshed": True,
                "expires_in": merged_tokens.get("expires_in"),
            }
        finally:
            if adapter is not None:
                try:
                    adapter.release(dist_name, owner=lock_owner)
                except Exception:
                    _log.debug("failed to release distributed lock %s", dist_name, exc_info=True)


def refresh_all_expiring_mcp_tokens(
    *,
    margin_s: float = PROACTIVE_REFRESH_MARGIN_S,
    transport: httpx.BaseTransport | None = None,
    now: float | None = None,
) -> dict[str, object]:
    """Sweep ``get_tokens_dir()`` and proactively refresh any expiring MCP OAuth tokens."""
    tdir = get_tokens_dir()
    if not tdir.is_dir():
        return {"checked": 0, "refreshed": 0, "errors": []}
    checked = 0
    refreshed = 0
    errors: list[str] = []
    for path in sorted(tdir.glob("*.json")):
        if not path.is_file():
            continue
        checked += 1
        try:
            res = refresh_expiring_mcp_token(
                path.stem,
                margin_s=margin_s,
                transport=transport,
                now=now,
            )
            if res.get("refreshed"):
                refreshed += 1
        except Exception as exc:
            errors.append(f"{path.stem}: {type(exc).__name__}: {exc}")
            _log.debug("proactive MCP OAuth refresh failed for %s", path.stem, exc_info=True)
    return {"checked": checked, "refreshed": refreshed, "errors": errors}
