"""Single MCP server client — stdio / streamable-http / sse transports.

Owns one ``ClientSession`` per server, held open by a supervisor
``asyncio.Task`` for the worker's lifetime. ``start()`` blocks until
``initialize`` + ``list_tools`` complete or the supervisor fails;
``call_tool()`` reuses the live session; ``stop()`` flags the
supervisor to exit, releasing the underlying transport.

Why a supervisor task instead of opening ``async with`` per call:
the official Python SDK exposes the session as a nested async-context-
manager (``async with stdio_client(...) as (r, w): async with
ClientSession(r, w) as session: ...``), and Python doesn't let us
"hold" a context manager across function calls without keeping its
``__aexit__`` pending — so the simplest cross-call-lifetime model is
to wrap the whole nested block inside one long-lived coroutine.
"""
from __future__ import annotations

import logging
import asyncio
import datetime
import os
import shlex
import threading
import time
from typing import Any, Callable, Optional

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.types import CallToolResult, Tool

from openprogram.host.security.url_policy import URLPolicyError, normalize_origin
from openprogram.host._platform.changes import signal

_log = logging.getLogger(__name__)

try:
    from mcp.client.streamable_http import (
        streamable_http_client as _modern_streamable_http_client,
    )
except ImportError:  # pragma: no cover - older supported MCP v1
    _modern_streamable_http_client = None

from .config import AUTH_BEARER, AUTH_OAUTH, HTTP, LOCAL, SSE, MCPServerConfig


# Recognise errors that indicate "the session/transport died but is
# probably recoverable by reconnecting" — claude-code calls this
# ``isMcpSessionExpiredError`` and uses the same signal to bounce.
#
# Conservative on purpose: false positives mean an extra reconnect
# attempt (cheap); false negatives mean a stuck-broken session that
# stays broken until the user notices.
_SESSION_EXPIRED_HINTS = (
    "session expired",
    "session not found",
    "Bad Request",          # streamable_http on a closed session_id
    "ClosedResourceError",  # anyio: peer closed the channel
    "EndOfStream",          # anyio: server hung up
    "ConnectError",         # httpx: TCP / TLS dropped
    "RemoteProtocolError",  # httpx: half-closed
    "PoolTimeout",          # httpx: queue stalled
    "401",                  # bearer / cookie auth expired
)


def _is_session_expired(exc: BaseException) -> bool:
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return True
    text = f"{type(exc).__name__}: {exc}".lower()
    if "timeout" in text or "timed out" in text:
        return True
    return any(h.lower() in text for h in _SESSION_EXPIRED_HINTS)


def _supervisor_error(config: MCPServerConfig, exc: BaseException) -> str:
    """Render supervisor failures without exposing remote-controlled details."""
    if config.type == LOCAL:
        return f"{type(exc).__name__}: {exc}"
    try:
        target = normalize_origin(config.url)
    except URLPolicyError as policy_error:
        target = policy_error.safe_url
    return f"{type(exc).__name__}: {target}"


# -- list_roots_callback shared across every session ----------------
#
# Called by the SDK whenever a server sends ``roots/list``. Reads
# host configuration fresh each time (load_roots is cheap — a small
# JSON file). Returning ``ErrorData`` would tell the server "this
# host doesn't support roots"; we return an empty list when no roots
# are configured because the host CAN support the capability, it
# just has no allowed paths to share yet.

# -- logging notifications ------------------------------------------
#
# Server-side ``notifications/message`` lines flow into the worker
# log + (when present) a process-wide subscriber list. The webui can
# tail logs via the existing event stream; here we just normalise the
# wire payload (level / logger / data) into one human-readable line
# per notification.

# Process-wide subscribers — webui SSE / WebSocket handlers register
# a sync callback here; we invoke each on every new log line. Kept
# untyped (a callable) to dodge a circular import on the webui types.
_log_subscribers: list = []
_log_subscribers_lock = threading.Lock()


# Recent-history ring buffer so a webui that connects late still sees
# something useful. 200 lines × N servers ≈ a few KB; small.
_log_history: list[dict] = []
_log_history_max = 200
_log_history_lock = threading.Lock()


def get_log_history() -> list[dict]:
    """Snapshot of recent log entries across all servers."""
    with _log_history_lock:
        return list(_log_history)


# MCP's syslog-style levels mapped onto ``logging``'s.
_MCP_LOG_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "notice": logging.INFO,
    "warning": logging.WARNING,
    "error": logging.ERROR,
    "critical": logging.CRITICAL,
    "alert": logging.CRITICAL,
    "emergency": logging.CRITICAL,
}


async def _handle_log_notification(server: str, params) -> None:  # noqa: ANN001
    level = getattr(params, "level", "info") or "info"
    logger_name = getattr(params, "logger", None)
    data = getattr(params, "data", None)
    if isinstance(data, (dict, list)):
        try:
            import json as _json
            text = _json.dumps(data, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            text = repr(data)
    else:
        text = str(data) if data is not None else ""

    # Worker log at the level the server gave, naming the server (and its
    # own logger) so grepping by server works.
    source = f"{server}/{logger_name}" if logger_name else server
    _log.log(_MCP_LOG_LEVELS.get(str(level).lower(), logging.INFO),
             "server %s: %s", source, text)

    entry = {
        "server": server,
        "level": level,
        "logger": logger_name,
        "text": text,
        "data": data,
        "ts": _now_ts(),
    }
    with _log_history_lock:
        _log_history.append(entry)
        if len(_log_history) > _log_history_max:
            del _log_history[: len(_log_history) - _log_history_max]

    # Fan out to live subscribers (webui streams).
    with _log_subscribers_lock:
        subs = list(_log_subscribers)
    for fn in subs:
        try:
            fn(server, level, logger_name, text, data)
        except Exception:  # noqa: BLE001
            # A subscriber is a web stream that may have gone away; one
            # failure must not stop the fan-out to the others.
            _log.debug("MCP log subscriber failed for server %s", server,
                       exc_info=True)


def _now_ts() -> float:
    import time as _t
    return _t.time()


class AppsClientSession(ClientSession):
    """A ``ClientSession`` whose ``initialize`` also advertises MCP Apps.

    The SDK builds ``capabilities`` with no way to add an extension, so the
    one outgoing ``initialize`` request is given
    ``capabilities.extensions["io.modelcontextprotocol/ui"]`` on its way out
    (Codex and ZCode send the same). Servers written against the MCP Apps SDK
    attach their views only when a client advertises it.
    """

    async def send_request(self, request, *args, **kwargs):  # noqa: ANN001 — SDK types
        from mcp.types import InitializeRequest
        from .apps import CLIENT_SETTINGS, EXTENSION_ID

        root = getattr(request, "root", None)
        if isinstance(root, InitializeRequest):
            capabilities = root.params.capabilities
            extensions = dict(getattr(capabilities, "extensions", None) or {})
            extensions[EXTENSION_ID] = dict(CLIENT_SETTINGS)
            capabilities.extensions = extensions
        return await super().send_request(request, *args, **kwargs)


async def _list_roots_callback(context):  # noqa: ANN001 — SDK type
    from mcp import types as _mcp_types
    from .config import load_roots
    entries = load_roots()
    return _mcp_types.ListRootsResult(
        roots=[
            _mcp_types.Root(uri=e["uri"], name=e.get("name"))
            for e in entries
        ],
    )


class MCPClient:
    """Holds one MCP server connection for the worker's lifetime."""

    def __init__(self, config: MCPServerConfig, *, force_sandbox: bool = False,
                 sandbox_cwd: str | None = None,
                 first_boot_transient_retries: int = 1,
                 reconnect_backoff_s: float = 1.0) -> None:
        self.config = config
        self.force_sandbox = force_sandbox
        self.sandbox_cwd = sandbox_cwd
        self.tools: list[Tool] = []
        self.error: Optional[str] = None
        self.last_used_at: float = time.monotonic()
        self._first_boot_transient_retries = max(0, int(first_boot_transient_retries))
        self._reconnect_backoff_s = max(0.0, float(reconnect_backoff_s))
        self._tools_changed_callbacks: list[Callable[[list[Tool]], Any]] = []
        self._refresh_lock = asyncio.Lock()
        self._inflight_calls: int = 0
        # Coarse classifier for the UI / management API:
        #   None             — healthy or never connected
        #   "transient"      — connection / session dropped; supervisor
        #                      is backing off + auto-reconnecting
        #   "needs_reauth"   — OAuth refresh_token rejected; supervisor
        #                      has stopped, user must clear tokens and
        #                      restart the server (the management UI
        #                      surfaces a Re-authenticate button)
        #   "circuit_open"   — transient budget exhausted; supervisor is
        #                      backing off cleanly and will auto-probe
        #   "fatal"          — non-recoverable startup failure (bad
        #                      command, etc.)
        self.error_kind: Optional[str] = None
        self._last_error: Optional[str] = None
        self._circuit_next_retry_at: float = 0.0
        self._session: Optional[ClientSession] = None
        self._session_generation: int = 0
        self._ready = asyncio.Event()
        self._shutdown = asyncio.Event()
        # Fires when call_tool / etc. notice the session is stale —
        # supervisor sees it, drops the current session block, and the
        # outer retry loop reconnects on the next iteration.
        self._reconnect_signal = asyncio.Event()
        self._supervisor_task: Optional[asyncio.Task] = None
        default_conc = 2 if config.type == LOCAL else 4
        raw_conc = os.environ.get("OPENPROGRAM_MCP_MAX_CONCURRENCY", "").strip()
        try:
            eff_conc = max(1, min(16, int(raw_conc))) if raw_conc else default_conc
        except ValueError:
            eff_conc = default_conc
        self._call_sem = asyncio.Semaphore(eff_conc)
        # Alias preserved for callers accessing _call_lock as an async context manager.
        self._call_lock = self._call_sem

    @property
    def is_ready(self) -> bool:
        return self._session is not None and self.error is None

    def touch(self) -> None:
        """Record recent client activity for idle lifecycle tracking."""
        self.last_used_at = time.monotonic()

    def on_tools_changed(self, callback: Callable[[list[Tool]], Any]) -> None:
        """Register a sync or async callback invoked after ``tools/list`` refresh."""
        self._tools_changed_callbacks.append(callback)

    async def refresh_tools(self) -> list[Tool]:
        """Re-fetch ``tools/list`` on the live session and notify listeners."""
        if self._session is None:
            return list(self.tools)
        async with self._refresh_lock:
            if self._session is None:
                return list(self.tools)
            async with self._call_lock:
                result = await self._session.list_tools()
            snapshot = list(result.tools)
            self.tools = snapshot
            self.touch()
            for cb in list(self._tools_changed_callbacks):
                try:
                    outcome = cb(list(snapshot))
                    if asyncio.iscoroutine(outcome) or isinstance(outcome, asyncio.Future):
                        await outcome
                except Exception:  # noqa: BLE001
                    _log.warning("on_tools_changed callback failed for %s", self.config.name, exc_info=True)
        self._announce()
        return list(snapshot)

    def _connection_failure(self, kind: str | None = None) -> RuntimeError:
        stable_kind = kind or self.error_kind or "fatal"
        if stable_kind not in {"needs_reauth", "transient", "fatal", "timeout", "circuit_open"}:
            stable_kind = "fatal"
        return RuntimeError(f"mcp_server_unavailable:{stable_kind}")

    async def start(self) -> None:
        """Spawn the subprocess (or open the HTTP session), initialize,
        fetch tool list.

        Returns when ``self._ready`` fires — supervisor sets it both on
        successful initialize+list_tools and on any startup failure.
        Caller should check ``self.error`` after start returns.
        """
        if self._supervisor_task is not None:
            return
        self._supervisor_task = asyncio.create_task(
            self._supervisor(),
            name=f"mcp-supervisor:{self.config.name}",
        )
        try:
            # Bound the wait so a hung subprocess / unresponsive server
            # doesn't pin worker startup.
            await asyncio.wait_for(self._ready.wait(),
                                    timeout=self.config.timeout_seconds)
        except asyncio.TimeoutError:
            self.error = (
                f"server did not become ready within "
                f"{self.config.timeout_seconds}s"
            )
            self._shutdown.set()
            self._announce()
            return

    def _announce(self) -> None:
        """Tell the open MCP pages this server's status changed."""
        signal("mcp", self.config.name)

    async def stop(self) -> None:
        """Trigger shutdown and wait for the supervisor to clean up."""
        self._shutdown.set()
        if self._supervisor_task is not None:
            try:
                await asyncio.wait_for(self._supervisor_task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._supervisor_task.cancel()

    # -- resources / prompts (MCP protocol primitives besides tools) --

    async def list_resources(self) -> list[dict]:
        """Server's resources/list response, flattened to dict list.

        Returns ``[]`` (not error) for servers that don't expose any
        resources, so the listing tool can join across N servers
        without each having to support resources.
        """
        if self._session is None:
            raise self._connection_failure()
        try:
            result = await self._session.list_resources()
        except Exception:  # noqa: BLE001 — servers without capability raise
            return []
        # A tool's view (``ui://``, MCP Apps) is for the chat to show, not
        # for the model to list; reading one by URI still works (Claude Code
        # leaves them out of its resource list the same way).
        return [r.model_dump(mode="json", exclude_none=True)
                for r in result.resources if not str(r.uri).startswith("ui://")]

    async def _run_with_reconnect(self, op_fn: Callable[[ClientSession], Any]):
        remote_error: RuntimeError | None = None
        for attempt in range(2):
            probe_timeout = (
                min(15.0, max(3.0, float(self.config.timeout_seconds)))
                if self.error_kind == "circuit_open" and time.monotonic() >= self._circuit_next_retry_at
                else 0.0
            )
            await self._await_session_ready(timeout=probe_timeout)
            retry = False
            session = self._session
            stale_generation = self._session_generation
            if session is None:
                raise self._connection_failure()
            try:
                self.touch()
                self._inflight_calls += 1
                async with self._call_sem:
                    return await op_fn(session)
            except Exception as e:  # noqa: BLE001
                if attempt == 0 and _is_session_expired(e):
                    retry = True
                elif self.config.is_remote:
                    remote_error = RuntimeError(_supervisor_error(self.config, e))
                else:
                    raise
            finally:
                self._inflight_calls = max(0, self._inflight_calls - 1)
                self.touch()
            if retry:
                has_supervisor = self._supervisor_task is not None and not self._supervisor_task.done()
                self._signal_reconnect(expected_generation=stale_generation)
                await self._await_session_ready(
                    timeout=15,
                    after_generation=stale_generation if has_supervisor else None,
                )
                continue
            if remote_error is not None:
                break
        if remote_error is not None:
            raise remote_error from None
        raise RuntimeError("unreachable")

    async def read_resource(self, uri: str) -> list[dict]:
        """Server's resources/read response — list of content blocks."""
        from pydantic import AnyUrl

        result = await self._run_with_reconnect(
            lambda session: session.read_resource(AnyUrl(uri)),
        )
        return [c.model_dump(mode="json", exclude_none=True)
                for c in result.contents]

    async def list_prompts(self) -> list[dict]:
        """Server's prompts/list response, flattened to dict list.

        Returns ``[]`` for servers without prompt support.
        """
        if self._session is None:
            raise self._connection_failure()
        try:
            result = await self._session.list_prompts()
        except Exception:  # noqa: BLE001
            return []
        return [p.model_dump(mode="json", exclude_none=True)
                for p in result.prompts]

    async def get_prompt(self, name: str,
                         arguments: Optional[dict] = None) -> dict:
        """Server's prompts/get response — rendered messages."""
        result = await self._run_with_reconnect(
            lambda session: session.get_prompt(name, arguments or {}),
        )
        return result.model_dump(mode="json", exclude_none=True)

    async def complete_argument(self, *,
                                ref_kind: str, ref_name: str,
                                arg_name: str, arg_value: str,
                                context_arguments: Optional[dict] = None,
                                ) -> dict:
        """Ask the server for completion candidates for one argument
        of a prompt or resource template.

        ``ref_kind`` is ``"prompt"`` or ``"resource"``. The shape of
        the return is the standard MCP CompleteResult envelope
        (``completion.values``, ``completion.total``, ``completion.hasMore``).
        Returns an empty completion result for servers that don't
        support the capability rather than raising.
        """
        from mcp.types import PromptReference, ResourceTemplateReference

        if ref_kind == "prompt":
            ref: Any = PromptReference(type="ref/prompt", name=ref_name)
        elif ref_kind == "resource":
            ref = ResourceTemplateReference(
                type="ref/resource", uri=ref_name,
            )
        else:
            raise ValueError(
                f"ref_kind must be 'prompt' or 'resource', got {ref_kind!r}"
            )

        try:
            result = await self._run_with_reconnect(
                lambda session: session.complete(
                    ref,
                    argument={"name": arg_name, "value": arg_value},
                    context_arguments=context_arguments,
                ),
            )
        except Exception:  # noqa: BLE001 — server may not support it
            return {"completion": {"values": [], "total": 0, "hasMore": False}}
        return result.model_dump(mode="json", exclude_none=True)

    async def call_tool(self, tool_name: str,
                        arguments: Optional[dict]) -> CallToolResult:
        """Dispatch a ``tools/call`` to the server with timeout/drop auto-reconnect."""
        timeout_delta = datetime.timedelta(seconds=self.config.timeout_seconds)
        return await self._run_with_reconnect(
            lambda session: session.call_tool(
                tool_name,
                arguments=arguments or {},
                read_timeout_seconds=timeout_delta,
            ),
        )

    async def _await_session_ready(
        self, *, timeout: float = 0.0, after_generation: int | None = None,
    ) -> None:
        """Wait until ``self._session`` is populated by the supervisor.

        ``timeout=0`` (default) returns immediately — caller already
        checked. After a reconnect we pass a short timeout and
        ``after_generation`` so callers wait for a fresh session.
        """
        if (
            self._session is not None
            and self.error_kind != "needs_reauth"
            and (after_generation is None or self._session_generation > after_generation)
        ):
            return
        if self.error_kind in ("needs_reauth", "fatal"):
            raise self._connection_failure()
        if self.error_kind == "circuit_open":
            now_m = time.monotonic()
            if timeout > 0 and now_m >= self._circuit_next_retry_at:
                # Atomically push retry deadline forward so concurrent callers
                # do not stampede reconnect probes on an open circuit.
                self._circuit_next_retry_at = now_m + min(5.0, float(timeout))
                after_generation = self._session_generation
                self._reconnect_signal.set()
            else:
                raise self._connection_failure()
        if timeout <= 0:
            raise self._connection_failure()
        deadline = time.monotonic() + float(timeout)
        while True:
            if (
                self._session is not None
                and self.error_kind != "needs_reauth"
                and (after_generation is None or self._session_generation > after_generation)
            ):
                return
            if self.error_kind in ("needs_reauth", "fatal"):
                raise self._connection_failure()
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise self._connection_failure("timeout")
            try:
                await asyncio.wait_for(self._ready.wait(), timeout=min(0.25, rem))
            except asyncio.TimeoutError:
                continue
            if self.error_kind == "circuit_open" and (after_generation is None or self._session_generation <= after_generation):
                if time.monotonic() >= self._circuit_next_retry_at:
                    raise self._connection_failure()

    def _signal_reconnect(self, *, expected_generation: int | None = None) -> None:
        """Notify the supervisor to drop + rebuild the session."""
        if expected_generation is not None and self._session_generation != expected_generation:
            return
        if self._supervisor_task is not None and not self._supervisor_task.done():
            self._session = None
            self._ready.clear()
        self._reconnect_signal.set()

    # -- supervisor ---------------------------------------------------
    async def _supervisor(self) -> None:
        """Long-lived task — holds the transport + ClientSession open.

        Retry policy: on transient transport failures (network drop,
        session expiry that refresh fixed silently, remote restart)
        the supervisor sleeps with exponential backoff and reconnects.
        ``OAuthRegistrationError`` and ``OAuthTokenError`` mean the
        user has to re-authorise — we stop trying and set
        ``error_kind="needs_reauth"`` so the UI can surface a re-auth
        button. ``CancelledError`` propagates.
        """
        # Resolve exception classes once. The OAuth ones only exist
        # for HTTP-transport remote servers; we import lazily so a
        # stdio-only worker doesn't pull the auth submodule.
        try:
            from mcp.client.auth import (
                OAuthRegistrationError,
                OAuthTokenError,
            )
            _REAUTH_ERRORS: tuple = (OAuthRegistrationError, OAuthTokenError)
        except Exception:  # noqa: BLE001
            _REAUTH_ERRORS = ()

        backoff = self._reconnect_backoff_s
        attempt = 0
        max_transient_attempts = 6     # ~63s cumulative across the back-offs
        ever_healthy = False
        first_boot_attempt = 0
        cb_delay = 15.0

        while not self._shutdown.is_set():
            try:
                self._reconnect_signal.clear()
                if self.config.type == LOCAL:
                    await self._run_local()
                elif self.config.type == HTTP:
                    await self._run_http()
                elif self.config.type == SSE:
                    await self._run_sse()
                else:
                    raise RuntimeError(
                        f"unsupported transport: {self.config.type}"
                    )
                # Clean exit from the session block — either
                # ``_shutdown`` was set (stop()) or
                # ``_reconnect_signal`` fired (call_tool flagged a
                # stale session). Either way, the ``async with`` ran
                # to completion without raising; no error to record.
                if self._shutdown.is_set():
                    return
                # Otherwise it was a reconnect request — reset the
                # backoff (this isn't a failure) and loop to reconnect.
                attempt = 0
                backoff = self._reconnect_backoff_s
                cb_delay = 15.0
                self.error = None
                self.error_kind = None
                continue
            except asyncio.CancelledError:
                raise
            except _REAUTH_ERRORS:
                # refresh_token rejected, dynamic client registration
                # rejected — the user must clear tokens and walk the
                # OAuth flow again. Stop retrying.
                self.error = "mcp_reauthentication_required"
                self.error_kind = "needs_reauth"
                self._ready.set()
                return
            except Exception as exc:  # noqa: BLE001
                if (self._ready.is_set() and self._session is not None) or self._session_generation > 0:
                    ever_healthy = True
                self._session = None
                first_boot_retry = (
                    not ever_healthy
                    and isinstance(exc, (ConnectionError, TimeoutError))
                    and first_boot_attempt < self._first_boot_transient_retries
                )
                if first_boot_retry:
                    first_boot_attempt += 1
                    _log.info(
                        "'%s' first-boot transient failure (%s; attempt %s/%s)",
                        self.config.name, type(exc).__name__,
                        first_boot_attempt, self._first_boot_transient_retries,
                    )
                    if backoff > 0:
                        try:
                            await asyncio.wait_for(self._shutdown.wait(), timeout=backoff)
                            return
                        except asyncio.TimeoutError:
                            pass
                    continue
                if ever_healthy and attempt < max_transient_attempts:
                    self.error = "mcp_connection_transient"
                    self.error_kind = "transient"
                    self._announce()
                    attempt += 1
                    _log.info(
                        "'%s' transient connection failure (attempt %s/%s); retrying in %.1fs",
                        self.config.name, attempt, max_transient_attempts, backoff,
                    )
                    try:
                        await asyncio.wait_for(self._shutdown.wait(),
                                                timeout=backoff)
                        return  # stop() arrived mid-backoff
                    except asyncio.TimeoutError:
                        pass
                    backoff = min(backoff * 2, 30.0) if backoff > 0 else 0.0
                    continue
                # Local missing binary cannot self-heal without config change.
                if not ever_healthy and self.config.type == LOCAL and isinstance(exc, FileNotFoundError):
                    self._last_error = _supervisor_error(self.config, exc)
                    self.error = "mcp_server_unavailable"
                    self.error_kind = "fatal"
                    self._ready.set()
                    return
                # Transient budget exhausted — enter circuit_open backoff so
                # background recovery + on-demand probe remain alive.
                self._last_error = _supervisor_error(self.config, exc)
                self.error = "mcp_circuit_open"
                self.error_kind = "circuit_open"
                self._circuit_next_retry_at = time.monotonic() + cb_delay
                self._ready.set()
                self._announce()
                wait_sh = asyncio.create_task(self._shutdown.wait())
                wait_rc = asyncio.create_task(self._reconnect_signal.wait())
                try:
                    done, pending = await asyncio.wait(
                        {wait_sh, wait_rc},
                        timeout=cb_delay,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    for pt in pending:
                        pt.cancel()
                    if pending:
                        await asyncio.gather(*pending, return_exceptions=True)
                finally:
                    for t in (wait_sh, wait_rc):
                        if not t.done():
                            t.cancel()
                if self._shutdown.is_set():
                    return
                self._reconnect_signal.clear()
                cb_delay = min(120.0, cb_delay * 2.0)
                attempt = max(0, max_transient_attempts - 1)
                backoff = self._reconnect_backoff_s
                continue
            finally:
                # Session reference is cleared when the ``async with``
                # exits; defensive nil-out so callers don't see a
                # stale ClientSession reference.
                if not self._reconnect_signal.is_set() or self._shutdown.is_set():
                    self._session = None
                # Connected, dropped, retrying or failed: the status changed.
                self._announce()

    async def _run_local(self) -> None:
        params = self._local_parameters()
        async with stdio_client(params) as (read, write):
            await self._run_session(read, write)

    def _local_parameters(self) -> StdioServerParameters:
        from openprogram.host import sandbox

        cmd = self.config.command
        if not self.force_sandbox:
            safe_env = {
                k: v for k, v in os.environ.items()
                if not sandbox._SECRET_NAME.search(k)
            }
            params = StdioServerParameters(
                command=cmd[0],
                args=cmd[1:],
                env={**safe_env, **self.config.env},
            )
        else:
            from openprogram.host.backend.local import _invocation

            policy = sandbox.resolve_policy(session_enabled=True) or sandbox.SandboxPolicy()
            reason = sandbox.unavailable_reason()
            if reason is not None:
                raise sandbox.SandboxUnavailable(f"a one-shot MCP test runs only in the sandbox: {reason}")
            command = shlex.join(cmd)
            args, use_shell, env, _sandboxed = _invocation(
                command,
                cwd=self.sandbox_cwd,
                policy=policy,
            )
            if use_shell or not isinstance(args, list) or not args:
                raise RuntimeError("forced MCP sandbox did not return fixed argv")
            safe_config_env = sandbox.child_env(policy, self.config.env)
            merged_env = {**(env or {}), **safe_config_env}
            params = StdioServerParameters(
                command=args[0],
                args=args[1:],
                env=merged_env,
                cwd=self.sandbox_cwd,
            )
        _log.info(
            "'%s' local launch argv=%r env_keys=%s sandbox=%s",
            self.config.name, cmd, sorted(self.config.env),
            "forced" if self.force_sandbox else "owner-configured",
        )
        return params

    async def _run_http(self) -> None:
        headers, auth = await self._build_remote_auth()
        factory = self._managed_http_client_factory()
        if _modern_streamable_http_client is not None:
            managed = factory(
                headers=headers,
                auth=auth,
                timeout=self.config.timeout_seconds,
            )
            async with managed:
                async with _modern_streamable_http_client(
                    self.config.url,
                    http_client=managed,
                ) as (read, write, _get_session_id):
                    await self._run_session(read, write)
            return

        from mcp.client.streamable_http import streamablehttp_client

        async with streamablehttp_client(
            self.config.url,
            headers=headers,
            auth=auth,
            timeout=self.config.timeout_seconds,
            httpx_client_factory=factory,
        ) as (read, write, _get_session_id):
            await self._run_session(read, write)

    async def _run_sse(self) -> None:
        from mcp.client.sse import sse_client
        headers, auth = await self._build_remote_auth()
        async with sse_client(
            self.config.url,
            headers=headers,
            auth=auth,
            timeout=self.config.timeout_seconds,
            httpx_client_factory=self._managed_http_client_factory(),
        ) as (read, write):
            await self._run_session(read, write)

    def _managed_http_client_factory(self):
        """Return the MCP SDK v1 factory bound to this server's exact origin."""
        from openprogram.host.security.safe_http import configured_safe_async_client
        from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

        transport = "sse" if self.config.type == "sse" else "http"
        consumer = f"mcp.configured.{transport}"
        origin = normalize_origin(self.config.url)
        exception = OwnerURLException(consumer=consumer, origin=origin)

        def factory(headers=None, timeout=None, auth=None):
            client = configured_safe_async_client(
                consumer,
                self.config.url,
                owner_exception=exception,
            )
            if headers:
                client.headers.update(headers)
            if timeout is not None:
                timeout_seconds = (
                    timeout.total_seconds()
                    if isinstance(timeout, datetime.timedelta)
                    else timeout
                )
                client.timeout = httpx.Timeout(timeout_seconds)
            if auth is not None:
                client._auth = auth
            return client

        return factory

    async def _run_session(self, read, write) -> None:
        from mcp.types import SamplingCapability
        from .elicitation import elicitation_callback
        from .sampling import sampling_callback

        # Bind the server name into the logging callback so log lines
        # show which server emitted them — a single shared callback
        # would lose that.
        server_name = self.config.name

        async def _logging_callback(params) -> None:
            await _handle_log_notification(server_name, params)

        refresh_tasks: set[asyncio.Task] = set()

        async def _message_handler(message: Any) -> None:
            root = getattr(message, "root", message)
            method = getattr(root, "method", None)
            is_tools_changed = method == "notifications/tools/list_changed"
            if not is_tools_changed:
                try:
                    from mcp.types import ToolListChangedNotification
                    is_tools_changed = isinstance(root, ToolListChangedNotification)
                except ImportError:
                    is_tools_changed = False
            if is_tools_changed:
                task = asyncio.create_task(
                    self.refresh_tools(),
                    name=f"mcp-refresh-tools:{server_name}",
                )
                refresh_tasks.add(task)
                task.add_done_callback(refresh_tasks.discard)

        async with AppsClientSession(
            read, write,
            list_roots_callback=_list_roots_callback,
            sampling_callback=sampling_callback,
            sampling_capabilities=SamplingCapability(),
            elicitation_callback=elicitation_callback,
            logging_callback=_logging_callback,
            message_handler=_message_handler,
        ) as session:
            await session.initialize()
            result = await session.list_tools()
            self._session = session
            self._session_generation += 1
            session_gen = self._session_generation
            self.tools = list(result.tools)
            self.touch()
            # Once we've reached this point at least once, clear any
            # leftover transient-error message so a successful
            # reconnection stops surfacing the prior failure to the UI.
            self.error = None
            self.error_kind = None
            self._last_error = None
            self._ready.set()
            self._announce()
            # Hold the session open until either shutdown
            # (stop / worker exit) or a reconnect signal (call_tool
            # caught a session-expired error and wants the supervisor
            # to drop + rebuild). Either way, returning here exits the
            # ``async with`` and closes the underlying session.
            async def _ping_watchdog() -> None:
                interval_s = min(30.0, max(10.0, float(self.config.timeout_seconds)))
                consecutive_fails = 0
                while not self._shutdown.is_set() and not self._reconnect_signal.is_set():
                    await asyncio.sleep(interval_s)
                    if self._shutdown.is_set() or self._reconnect_signal.is_set():
                        return
                    if self._inflight_calls > 0 or not hasattr(session, "send_ping"):
                        consecutive_fails = 0
                        continue
                    try:
                        async with self._call_sem:
                            await asyncio.wait_for(session.send_ping(), timeout=10.0)
                        consecutive_fails = 0
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        consecutive_fails += 1
                        if consecutive_fails >= 2:
                            _log.info(
                                "'%s' failed %s idle health pings; reconnecting",
                                server_name,
                                consecutive_fails,
                            )
                            self._signal_reconnect(expected_generation=session_gen)
                            return

            shutdown_task = asyncio.create_task(self._shutdown.wait())
            reconnect_task = asyncio.create_task(self._reconnect_signal.wait())
            ping_task = asyncio.create_task(_ping_watchdog(), name=f"mcp-ping:{server_name}")
            try:
                done, _ = await asyncio.wait(
                    {shutdown_task, reconnect_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                all_tasks = (shutdown_task, reconnect_task, ping_task, *list(refresh_tasks))
                for t in all_tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*all_tasks, return_exceptions=True)
            # Either way, exit the with-block so the session closes
            # cleanly. The supervisor's outer loop reads the events
            # to decide whether to retry or stop.

    # -- remote auth --------------------------------------------------
    async def _build_remote_auth(self) -> tuple[dict[str, str],
                                                Optional[httpx.Auth]]:
        """Construct headers + ``httpx.Auth`` for the remote transport.

        Bearer tokens get folded into the request headers directly
        (cheaper than wrapping httpx.Auth for a static token). OAuth
        is delegated to :class:`~.token_storage.PersistentOAuthProvider`
        (the MCP SDK's ``OAuthClientProvider`` plus restart-surviving
        token/expiry/discovery state) — we provide the file-backed
        storage + the browser redirect / localhost callback glue.
        """
        headers = dict(self.config.headers)
        if self.config.auth_kind == AUTH_BEARER:
            if self.config.bearer_token:
                # Don't clobber a user-supplied Authorization header.
                headers.setdefault(
                    "Authorization",
                    f"Bearer {self.config.bearer_token}",
                )
            else:
                _log.warning("'%s': bearer auth selected but no token configured",
                             self.config.name)
            return headers, None

        if self.config.auth_kind == AUTH_OAUTH:
            from mcp.shared.auth import OAuthClientMetadata

            from .oauth_flow import LocalhostCallback, _make_redirect_handler
            from .token_storage import (
                FileTokenStorage,
                PersistentOAuthProvider,
            )

            oauth_cfg = self.config.oauth
            # OAuthSettings defaults already applied by parse_entry,
            # but be defensive in case a remote config came in without
            # the oauth block (kind=oauth, no settings).
            client_name = (oauth_cfg.client_name if oauth_cfg
                           else "OpenProgram")
            requested_port = (oauth_cfg.redirect_port if oauth_cfg
                              else 0)
            scope = oauth_cfg.scope if oauth_cfg else None
            client_id = oauth_cfg.client_id if oauth_cfg else None

            storage = FileTokenStorage(self.config.name)

            # Resolve the callback port ONCE per supervisor lifetime.
            # The SDK reads redirect_uris[0] from client_metadata when
            # building the auth URL and again when exchanging the code,
            # so it must not drift across attempts. Preference order:
            #   1. explicitly configured redirect_port
            #   2. the port the stored client registration was made
            #      with — re-auth must present a redirect_uri the
            #      server actually has on file for our client_id
            #   3. a fresh free port (first-ever auth)
            # ponytail: if the registered port is occupied at re-auth
            # time the callback bind fails and the user must clear
            # auth; fall back to re-registration if that ever bites.
            if requested_port:
                port = int(requested_port)
            else:
                port = storage.stored_redirect_port() or 0
            if not port:
                from .oauth_flow import _pick_free_port
                port = _pick_free_port("127.0.0.1")
            redirect_uri = f"http://127.0.0.1:{port}/callback"

            client_metadata = OAuthClientMetadata(
                client_name=client_name,
                redirect_uris=[redirect_uri],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                token_endpoint_auth_method=(
                    "client_secret_post" if (oauth_cfg and
                                             oauth_cfg.client_secret)
                    else "none"
                ),
                scope=scope,
            )

            # If the user pre-registered a client, seed storage with
            # client_info so the SDK skips dynamic registration.
            # Awaited (not fire-and-forget) — the provider reads
            # storage on its first request, which can race a pending
            # task and dynamically register a client we already have.
            if client_id and await storage.get_client_info() is None:
                from mcp.shared.auth import OAuthClientInformationFull
                await storage.set_client_info(
                    OAuthClientInformationFull(
                        client_id=client_id,
                        client_secret=(
                            oauth_cfg.client_secret if oauth_cfg
                            else None
                        ),
                        redirect_uris=[redirect_uri],
                    )
                )

            async def _callback_handler() -> tuple[str, Optional[str]]:
                cb = LocalhostCallback(
                    port=port,
                    timeout=self.config.timeout_seconds * 2 + 60,
                )
                await cb.start()
                try:
                    return await cb.wait()
                finally:
                    await cb.close()

            provider = PersistentOAuthProvider(
                server_url=self.config.url,
                client_metadata=client_metadata,
                storage=storage,
                redirect_handler=_make_redirect_handler(port),
                callback_handler=_callback_handler,
                timeout=self.config.timeout_seconds * 2 + 60,
            )
            return headers, provider

        return headers, None

    # -- diagnostics --------------------------------------------------
    def auth_status(self) -> dict[str, Any]:
        """Snapshot of authentication state for the management UI."""
        out: dict[str, Any] = {
            "kind": self.config.auth_kind,
            "authenticated": True,
        }
        if not self.config.is_remote:
            return out
        if self.config.auth_kind == AUTH_BEARER:
            out["authenticated"] = bool(self.config.bearer_token)
        elif self.config.auth_kind == AUTH_OAUTH:
            from .token_storage import FileTokenStorage
            out["authenticated"] = FileTokenStorage(
                self.config.name).has_tokens()
        return out
