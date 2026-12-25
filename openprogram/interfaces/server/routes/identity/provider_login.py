"""Unified provider-login session endpoints (P1 step 3).

Drives the surface-agnostic login driver (``openprogram/models/auth/login_driver``)
from the web UI — and, by reusing these same endpoints, the TUI. A
``_RemoteLoginUi`` forwards the driver's ``open_url`` / ``prompt`` /
``show_progress`` / ``show_code`` interactions into a polled session; the
frontend renders them and posts back any code/key the driver asks for. It's the
same flow the CLI runs in the terminal, now reachable from the browser, so every
provider's native login works from every surface instead of "go use the other
one".

Shape:
  POST /api/providers/{name}/login/start   {method?, label?, api_key?}
      -> {session, method}; spawns the login coroutine in the background.
  GET  /api/providers/{name}/login/poll?session=&cursor=&version=&wait=
      -> {events[], cursor, version, waiting, prompt, done, ok, error, name, label}
         (``name`` the id of the credential the sign-in added or renewed).
         With ``wait`` (seconds, at most 25) and the ``version`` last read,
         the answer is held until the session changes or the wait ends, so
         a window is told the outcome as it happens instead of asking on a
         timer.
  POST /api/providers/{name}/login/submit  {session, value}
      -> {ok}; resolves the driver's pending prompt with `value`.

`poll` is an idempotent read: it never destroys the session, so a final or
concurrent poll always reads the sticky terminal {done, ok, name} instead of
404-ing and clobbering a just-succeeded login. Sessions are cleaned by `_reap`
(run on every start AND every poll): done sessions after a short grace, and
abandoned ones after a TTL — and an abandoned prompt self-terminates because the
prompt wait is bounded by `asyncio.wait_for`.
"""
from __future__ import annotations

import logging
import asyncio
import secrets
import time
from typing import Any

from fastapi import Body, Request
from fastapi.responses import JSONResponse

from openprogram.host._platform.language import chinese_of, said, tr
from openprogram.interfaces.server.rbac import require_owner_route

_log = logging.getLogger(__name__)


def _require_owner(request: Request | None) -> JSONResponse | None:
    if request is None:
        return None
    _, auth_err = require_owner_route(request, "system:reload")
    return auth_err

# session_id -> _LoginSession
_SESSIONS: dict[str, "_LoginSession"] = {}
_SESSION_TTL = 600.0   # abandoned (never-finished) sessions reaped after 10 min
_DONE_GRACE = 60.0     # finished sessions kept this long so late polls read them
_MAX_WAIT = 25.0       # longest a poll is held for a change


class _LoginSession:
    def __init__(self) -> None:
        self.events: list[dict] = []        # ordered UI events for the frontend
        self.pending: dict | None = None    # {message, secret, future} while prompting
        self.done: bool = False
        self.ok: bool = False
        self.error_code: str | None = None
        self.error: str | None = None
        self.name: str | None = None        # the saved credential's id on success
        self.label: str | None = None       # saved human-readable label
        self.task: asyncio.Task | None = None
        self.started_at: float = time.time()
        self.done_at: float | None = None
        #: Moves with every change a poll reports; a held poll waits for it.
        self.version: int = 0
        self._changed: asyncio.Event | None = None

    def touch(self) -> None:
        """Something a poll reports changed: release the polls held for it."""
        self.version += 1
        changed, self._changed = self._changed, None
        if changed is not None:
            changed.set()

    async def changed_since(self, version: int, timeout: float) -> None:
        """Return once the session moved past ``version``, or after ``timeout``."""
        if self.version != version or self.done or timeout <= 0:
            return
        if self._changed is None:
            self._changed = asyncio.Event()
        try:
            await asyncio.wait_for(self._changed.wait(), timeout)
        except asyncio.TimeoutError:
            pass


class _RemoteLoginUi:
    """LoginUi that forwards the driver's interactions to a polled session."""

    def __init__(self, sess: _LoginSession) -> None:
        self._s = sess

    async def open_url(self, url: str) -> None:
        self._s.events.append({"type": "open_url", "url": url})
        self._s.touch()

    async def show_progress(self, message: str) -> None:
        self._s.events.append({"type": "progress", "message": message})
        self._s.touch()

    async def show_code(self, user_code: str, verification_uri: str) -> None:
        self._s.events.append(
            {"type": "code", "user_code": user_code, "verification_uri": verification_uri}
        )
        self._s.touch()

    async def prompt(self, message: str, *, secret: bool = False) -> str:
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._s.pending = {"message": message, "secret": secret, "future": fut}
        self._s.events.append({"type": "prompt", "message": message, "secret": secret})
        self._s.touch()
        try:
            # Bound the wait so an abandoned prompt (tab closed, never submitted)
            # self-terminates instead of awaiting a future that never resolves.
            return await asyncio.wait_for(fut, timeout=_SESSION_TTL)
        finally:
            self._s.pending = None
            self._s.touch()


def _has_credentials(provider: str) -> bool:
    from openprogram.models.providers.settings.login_seed_models import _has_credentials as has
    return has(provider)


def _enable_after_first_sign_in(provider: str) -> None:
    """Turn on a provider whose first sign-in just landed; tell open tabs."""
    try:
        from openprogram.models.listing import toggle_provider
        from openprogram.models.providers.settings.storage import _read_providers_cfg
        if (_read_providers_cfg().get(provider) or {}).get("enabled"):
            return
        toggle_provider(provider, True)
        from openprogram.runtime.events import emit_ws_frame
        emit_ws_frame({"type": "agent_settings_changed", "data": {}})
    except Exception:
        _log.warning("%s not turned on after its first sign-in", provider, exc_info=True)


def _reap() -> None:
    """Drop finished sessions after a grace window and abandoned ones after the
    TTL (cancelling their still-running task). Idempotent; called on every
    start and poll so cleanup never depends on a later request arriving."""
    now = time.time()
    for sid in list(_SESSIONS):
        s = _SESSIONS.get(sid)
        if not s:
            continue
        expired = (
            (s.done and now - (s.done_at or s.started_at) > _DONE_GRACE)
            or (not s.done and now - s.started_at > _SESSION_TTL)
        )
        if not expired:
            continue
        if s.task and not s.task.done():
            s.task.cancel()
        _SESSIONS.pop(sid, None)


def register(app):
    @app.get("/api/providers/{name}/login/methods")
    async def login_methods_list(name: str, request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        from openprogram.models.auth.login.login_method_registry import login_method_payload
        methods = login_method_payload(name)
        return JSONResponse(content={
            "methods": methods,
            "default": methods[0]["id"] if methods else None,
        })

    @app.post("/api/providers/{name}/login/start")
    async def login_start(name: str, body: Any = Body(default=None), request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        _reap()
        # Resolve aliases (e.g. "codex" -> "openai-codex") so the driver gets a
        # canonical id, mirroring the CLI. Best-effort.
        try:
            from openprogram.models.auth.account.aliases import resolve as _resolve
            name = _resolve(name) or name
        except Exception:
            # Alias resolution is best-effort; the raw name is still a valid
            # id.
            _log.debug("provider alias resolution failed for %s", name, exc_info=True)
        from openprogram.models.auth.provider_policy import UNSUPPORTED_PROVIDERS
        if name in UNSUPPORTED_PROVIDERS:
            return JSONResponse(content={"error": "Unsupported provider"}, status_code=404)
        if not isinstance(body, dict):
            return JSONResponse(content={"error": "body must be a JSON object"}, status_code=400)
        unknown = sorted(set(body) - {"method", "label", "api_key"})
        if unknown:
            return JSONResponse(content={"error": f"unknown field: {unknown[0]}"}, status_code=400)
        b = body
        method = b.get("method", "")
        requested_label = b.get("label", "")
        api_key = b.get("api_key")
        if not isinstance(method, str):
            return JSONResponse(content={"error": "method must be a string"}, status_code=400)
        if api_key is not None and not isinstance(api_key, str):
            return JSONResponse(content={"error": "api_key must be a string"}, status_code=400)
        try:
            from openprogram.models.auth.account.account_labels import normalize_account_label
            requested_label = normalize_account_label(
                requested_label, allow_empty=True
            )
        except ValueError as exc:
            return JSONResponse(content={"error": said(exc)}, status_code=400)
        method = method.strip()
        if not method:
            from openprogram.models.auth.login.login_method_registry import default_method
            method = default_method(name)

        if name == "anthropic" and method != "api_key":
            return JSONResponse(content={"error": "Anthropic requires an API key"}, status_code=400)

        sess = _LoginSession()
        sid = secrets.token_hex(8)
        _SESSIONS[sid] = sess

        async def _drive() -> None:
            from openprogram.models.auth.login.login_driver import run_login
            from openprogram.models.auth.login.login_driver import persist
            had_credentials = _has_credentials(name)
            try:
                cred = await run_login(
                    name,
                    method,
                    _RemoteLoginUi(sess),
                    api_key=api_key,
                    label=requested_label,
                    source="web",
                )
                # Signing in again with the same account renews its row.
                cred = persist(cred)
                # A provider's first sign-in turns it on, as its first usable
                # key does (models/listing/key_check.py).
                if not had_credentials:
                    _enable_after_first_sign_in(name)
                # Providers without an account catalogue may still keep a
                # small first-login default set.
                try:
                    from openprogram.models.providers.settings.login_seed_models import enable_default_models_on_login
                    enable_default_models_on_login(name)
                except Exception:
                    # Login already persisted; missing default models only
                    # leave the picker empty.
                    _log.warning(
                        "default models not enabled after login to %s", name, exc_info=True)
                sess.name = cred.id
                sess.label = cred.display_label()
                sess.ok = True
                sess.done = True
                sess.done_at = time.time()
                sess.touch()
                # Subscription catalogues are account-specific and evolve.
                # Report login success before this network request so a slow
                # catalogue cannot leave the login UI spinning. The refresh
                # path persists the
                # last-known-good catalogue and auto-enables newly advertised
                # models while respecting explicit user disables.
                try:
                    from openprogram.models.listing import fetch_models_remote

                    await asyncio.to_thread(fetch_models_remote, name)
                except Exception:
                    # Login already reported success; the catalogue refreshes
                    # again on the next listing.
                    _log.warning(
                        "model catalogue refresh after login to %s failed", name, exc_info=True)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                from openprogram.models.auth.methods.pkce_oauth import OAuthExchangeError
                from openprogram.models.auth.types import AuthConfigError
                sess.error_code = e.category if isinstance(e, OAuthExchangeError) else None
                plain = isinstance(e, (AuthConfigError, OAuthExchangeError, TimeoutError, ValueError))
                english = str(e) if plain else f"{e.__class__.__name__}: {e}"
                sess.error = tr(english, chinese_of(e) or english)
            finally:
                if not sess.done:
                    sess.done = True
                    sess.done_at = time.time()
                    sess.touch()

        sess.task = asyncio.create_task(_drive())
        return JSONResponse(content={"session": sid, "method": method})

    @app.get("/api/providers/{name}/login/poll")
    async def login_poll(name: str, session: str = "", cursor: int = 0,
                         version: int | None = None, wait: float = 0.0,
                         request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        _reap()
        sess = _SESSIONS.get(session)
        if not sess:
            return JSONResponse(content={"error": "no such login session"}, status_code=404)
        if version is not None and cursor >= len(sess.events):
            # Held until the session changes: the outcome reaches the window
            # as it happens. A cancel or reap while held answers 404 below.
            await sess.changed_since(version, min(max(0.0, wait), _MAX_WAIT))
            if _SESSIONS.get(session) is not sess:
                return JSONResponse(content={"error": "no such login session"}, status_code=404)
        # Idempotent read — never pop here; `done` is sticky and a final/
        # concurrent poll must still read the terminal result. _reap cleans up.
        return JSONResponse(content={
            "events": sess.events[cursor:],
            "cursor": len(sess.events),
            "version": sess.version,
            "waiting": bool(sess.pending),
            "prompt": (
                {"message": sess.pending["message"], "secret": sess.pending["secret"]}
                if sess.pending else None
            ),
            "done": sess.done,
            "ok": sess.ok,
            "error": sess.error,
            "error_code": sess.error_code,
            "name": sess.name,
            "label": sess.label,
        })

    @app.post("/api/providers/{name}/login/submit")
    async def login_submit(name: str, body: dict = None, request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        b = body or {}
        sess = _SESSIONS.get((b.get("session") or "").strip())
        if not sess or not sess.pending:
            return JSONResponse(content={"error": "no pending prompt"}, status_code=409)
        fut = sess.pending["future"]
        accepted = not fut.done()
        if accepted:
            fut.set_result(str(b.get("value", "")))
        # Report whether the value was actually taken (vs a redundant/late submit).
        return JSONResponse(content={"ok": accepted})

    @app.post("/api/providers/{name}/login/cancel")
    async def login_cancel(name: str, body: dict = None, request: Request = None):
        auth_err = _require_owner(request)
        if auth_err is not None:
            return auth_err
        b = body or {}
        sid = (b.get("session") or "").strip()
        sess = _SESSIONS.pop(sid, None)
        if sess and sess.task and not sess.task.done():
            sess.task.cancel()
        if sess:
            sess.touch()
        return JSONResponse(content={"ok": True})
