"""Single MCP server client — stdio / streamable-http / sse transports.

Owns one ``ClientSession`` per server, held open by a supervisor
``asyncio.Task`` for the worker's lifetime. ``start()`` blocks until
``initialize`` + ``list_tools`` complete or the supervisor fails;
``call_tool()`` reuses the live session; ``stop()`` flags the
supervisor to exit, releasing the underlying transport.

A server whose tools are known can be in *standby*: it does not run, its
tools are listed, and the first request starts it (``enter_standby``,
``rest``). A session belongs to the event loop that opened it, and a chat
turn runs in a loop of its own, so every request is carried out on the
session's loop, whichever loop asks.

Why a supervisor task instead of opening ``async with`` per call:
the official Python SDK exposes the session as a nested async-context-
manager (``async with stdio_client(...) as (r, w): async with
ClientSession(r, w) as session: ...``), and Python doesn't let us
"hold" a context manager across function calls without keeping its
``__aexit__`` pending — so the simplest cross-call-lifetime model is
to wrap the whole nested block inside one long-lived coroutine.
"""
from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime
import errno
import hashlib
import logging
import math
import os
import secrets
import shlex
import shutil
import sys
import threading
import time
from dataclasses import replace
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import parse_qs, urlsplit

from anyio import ClosedResourceError
import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.shared.exceptions import McpError
from mcp.types import (
    CallToolResult,
    CancelledNotification,
    CancelledNotificationParams,
    CancelTaskRequest,
    CancelTaskRequestParams,
    CancelTaskResult,
    ClientNotification,
    ClientRequest,
    GetTaskRequest,
    GetTaskRequestParams,
    GetTaskResult,
    InitializeRequest,
    LATEST_PROTOCOL_VERSION,
    ListTasksRequest,
    ListTasksResult,
    PaginatedRequestParams,
    Tool,
)
from pydantic import AnyUrl, ValidationError

try:
    from mcp.types import PromptListChangedNotification as _PromptListChangedNotification
except ImportError:  # pragma: no cover - older supported MCP v1
    _PromptListChangedNotification = None  # type: ignore[assignment,misc]

try:
    from mcp.types import ResourceListChangedNotification as _ResourceListChangedNotification
except ImportError:  # pragma: no cover - older supported MCP v1
    _ResourceListChangedNotification = None  # type: ignore[assignment,misc]

from openprogram.host._platform.changes import signal
from openprogram.host.security import safe_http

_log = logging.getLogger(__name__)

#: Stored-token fingerprints for servers whose unattended start already hit SignInNeeded.
#: Cleared when the stored tokens change or the user starts an attended sign-in.
_reauth_needed: dict[str, str] = {}
_reauth_filter_installed = False


class _QuietSignInNeededFilter(logging.Filter):
    """Drop the MCP SDK's full traceback when an expected SignInNeeded ends an unattended flow."""

    def __init__(self, sign_in_cls: type[BaseException]) -> None:
        super().__init__()
        self._sign_in_cls = sign_in_cls

    def filter(self, record: logging.LogRecord) -> bool:
        if not record.exc_info or record.exc_info[1] is None:
            return True
        return not isinstance(_leaf_exception(record.exc_info[1]), self._sign_in_cls)


def _install_quiet_sign_in_filter(sign_in_cls: type[BaseException]) -> None:
    global _reauth_filter_installed
    if _reauth_filter_installed:
        return
    logging.getLogger("mcp.client.auth.oauth2").addFilter(_QuietSignInNeededFilter(sign_in_cls))
    _reauth_filter_installed = True


def _token_fingerprint(storage: Any) -> Optional[str]:
    stored = storage.stored()
    tok = stored.get("tokens") if isinstance(stored, dict) else None
    if not isinstance(tok, dict):
        return None
    raw = f"{tok.get('access_token') or ''}\0{tok.get('refresh_token') or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _clear_persisted_reauth(server_name: str) -> None:
    from .token_storage import FileTokenStorage

    FileTokenStorage(server_name).clear_reauth_needed()

try:
    from mcp.client.streamable_http import (
        streamable_http_client as _modern_streamable_http_client,
    )
except ImportError:  # pragma: no cover - older supported MCP v1
    _modern_streamable_http_client = None

from .apps import CLIENT_SETTINGS, EXTENSION_ID
from .authorization_servers import authorization_address
from .config import (
    AUTH_BEARER,
    AUTH_OAUTH,
    HTTP,
    LOCAL,
    SANDBOX_OFF,
    SANDBOX_REQUIRED,
    SSE,
    MCPServerConfig,
)
from .disclosure import failure_text, sign_in_detail, status_detail

_DANGEROUS_MCP_ENV_KEYS = frozenset({
    "LD_PRELOAD",
    "LD_LIBRARY_PATH",
    "DYLD_INSERT_LIBRARIES",
    "DYLD_LIBRARY_PATH",
    "DYLD_FRAMEWORK_PATH",
    "OPENPROGRAM_MASTER_KEY",
    "OPENPROGRAM_DATA_DIR",
})
_PROXY_ENV_KEYS = frozenset({
    "http_proxy",
    "HTTP_PROXY",
    "https_proxy",
    "HTTPS_PROXY",
    "all_proxy",
    "ALL_PROXY",
    "ws_proxy",
    "WS_PROXY",
    "wss_proxy",
    "WSS_PROXY",
    "no_proxy",
    "NO_PROXY",
    "OPENPROGRAM_SANDBOX_PROXY_TOKEN",
})


def _dump_mcp_item(item: Any) -> dict[str, Any]:
    dump = getattr(item, "model_dump", None)
    if callable(dump):
        return dump(mode="json", exclude_none=True)
    if isinstance(item, dict):
        return dict(item)
    return dict(vars(item))


def _format_prompts(prompts: list[Any]) -> list[dict[str, Any]]:
    return [_dump_mcp_item(p) for p in prompts]


def _format_resources(resources: list[Any]) -> list[dict[str, Any]]:
    # A tool's view (``ui://``, MCP Apps) is for the chat to show, not
    # for the model to list; reading one by URI still works (Claude Code
    # leaves them out of its resource list the same way).
    out: list[dict[str, Any]] = []
    for r in resources:
        uri = r.get("uri") if isinstance(r, dict) else getattr(r, "uri", None)
        if str(uri or "").startswith("ui://"):
            continue
        out.append(_dump_mcp_item(r))
    return out


# What is known about a request that got no result. It decides the two things
# that follow: whether the connection is made again, and whether the request
# may be sent a second time. A tool that writes must not run twice because an
# answer was late, so "no answer" and "not executed" are never the same.
_REFUSED = "refused"      # not executed: not sent, or turned away at the session
_LOST = "lost"            # sent; the connection ended before an answer
_SILENT = "silent"        # sent; no answer or progress within the limit
_ANSWERED = "answered"    # the server answered with an error, or our own fault

#: The transport refused or could not deliver the request.
_REFUSED_HINTS = (
    "session expired",
    "session not found",
    "session terminated",   # the SDK's word for a 404: the server restarted
    "bad request",          # streamable_http on a closed session_id
    "closedresourceerror",  # anyio: our side of the transport is closed
    "brokenresourceerror",
    "connecterror",         # httpx: TCP / TLS not established
    "pooltimeout",          # httpx: never left the queue
    "401",                  # bearer / cookie auth expired
)
_LOST_HINTS = ("endofstream", "remoteprotocolerror", "readerror", "connection closed")
#: What the SDK says for a server that does not know the session any more.
_SESSION_GONE = frozenset({"session terminated", "session not found", "session expired"})


class MCPCallUnanswered(RuntimeError):
    """A request the server may have carried out without telling the result."""


class _ServerSilent(TimeoutError):
    pass


class _ConnectionLost(ConnectionError):
    pass


class _InvalidAnswer(RuntimeError):
    """The tool ran and its result does not hold what the server declared."""

    #: The text quotes the result, so this is what is shown of it.
    shown_reason = "the tool ran, and its result does not hold what the tool declares"


def _failure_kind(exc: BaseException) -> str:
    if isinstance(exc, _ConnectionLost):
        return _LOST
    if isinstance(exc, (_InvalidAnswer, ValidationError)):
        return _ANSWERED  # its text quotes the answer
    if isinstance(exc, McpError):
        # The text of an answered error is the server's own ("upstream said
        # 401", "Session not found: tab 3"); only the SDK's own errors, whole,
        # speak of the connection.
        message = str(exc).strip().rstrip(".").lower()
        if message in _SESSION_GONE:
            return _REFUSED
        return _LOST if message == "connection closed" else _ANSWERED
    text = f"{type(exc).__name__}: {exc}".lower()
    if any(hint in text for hint in _REFUSED_HINTS):
        return _REFUSED
    if any(hint in text for hint in _LOST_HINTS):
        return _LOST
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or "timed out" in text:
        return _SILENT
    return _ANSWERED


#: Pages of one ``*/list`` answer that are followed; a server whose cursor
#: never ends is cut there.
_MAX_LIST_PAGES = 100
#: A connection that held this long starts the retry count anew.
_STABLE_SECONDS = 60.0
#: How long a request waits for a connection that is being made again.
_RECONNECT_WAIT_SECONDS = 15.0
#: The longest time between two pings of a connection.
_PING_SECONDS = 30.0
#: How long the user may take to finish a sign-in in the browser.
_SIGN_IN_SECONDS = 240.0
#: How long a task may stay out of reach before it is given up.
_TASK_UNREACHABLE_SECONDS = 600.0
#: How long the server is asked to keep a task and its result.
_TASK_TTL_MS = 24 * 3600 * 1000


def available(client: Any) -> bool:
    """Whether a request to ``client`` can be answered: its server is connected,
    starts with the request (also when its last start failed), or is being
    connected again."""
    return bool(client.is_ready or getattr(client, "starts_on_request", False)
                or getattr(client, "reconnecting", False))


def unreachable(exc: BaseException) -> bool:
    """The request got no answer because there is no connection."""
    return isinstance(exc, MCPCallUnanswered) or str(exc).startswith("mcp_server_unavailable:")


def _serves_task_calls(capabilities: Any) -> bool:
    """Whether the server runs ``tools/call`` as a task (``tasks.requests.tools.call``)."""
    found = capabilities
    for name in ("tasks", "requests", "tools", "call"):
        found = getattr(found, name, None)
    return found is not None


async def _every_page(list_page: Callable[..., Any], field: str) -> list:
    """All entries of a ``tools/list``-like request, following ``nextCursor``."""
    entries: list = []
    cursor: str | None = None
    seen: set[str] = set()
    for _ in range(_MAX_LIST_PAGES):
        result = await (list_page() if cursor is None else list_page(cursor))
        entries.extend(getattr(result, field))
        cursor = getattr(result, "nextCursor", None)
        if not cursor or cursor in seen:
            break
        seen.add(cursor)
    return entries


def _leaf_exception(exc: BaseException) -> BaseException:
    """The failure an exception group stands for.

    The stdio sandbox and the transports run in a TaskGroup, which wraps the
    one error it saw (a command that does not exist raises FileNotFoundError)
    in ``ExceptionGroup: unhandled errors in a TaskGroup``; the person needs
    the error inside.
    """
    for _ in range(16):
        if not isinstance(exc, BaseExceptionGroup) or not exc.exceptions:
            break
        inner = [e for e in exc.exceptions if not isinstance(e, asyncio.CancelledError)]
        exc = (inner or list(exc.exceptions))[0]
    return exc


def _supervisor_error(config: MCPServerConfig, exc: BaseException) -> str:
    """Render supervisor failures without exposing remote-controlled details."""
    exc = _leaf_exception(exc)
    if config.type == LOCAL:
        return f"{type(exc).__name__}: {exc}"
    return failure_text(config, exc)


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

    It also does two things the SDK leaves out: a request given up is told to
    the server (``notifications/cancelled``), which otherwise works on for
    nobody, and :attr:`ended` is set when the server's side of the connection
    closes, so that nobody waits for an answer that cannot come.
    """

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.ended = asyncio.Event()
        self._cancel_notices: set[asyncio.Task] = set()

    async def _receive_loop(self) -> None:
        try:
            await super()._receive_loop()
        finally:
            self.ended.set()

    def _give_up(self, request_id: int) -> None:
        async def notify() -> None:
            try:
                await asyncio.wait_for(self.send_notification(ClientNotification(CancelledNotification(
                    params=CancelledNotificationParams(requestId=request_id, reason="the client stopped waiting"),
                ))), timeout=5.0)
            except Exception:
                _log.debug("MCP cancellation of request %s not sent", request_id, exc_info=True)

        # A task of its own: the one that waited is being cancelled.
        task = asyncio.get_running_loop().create_task(notify(), name=f"mcp-cancel:{request_id}")
        self._cancel_notices.add(task)
        task.add_done_callback(self._cancel_notices.discard)

    async def send_request(self, request, *args, **kwargs):  # noqa: ANN001 — SDK types
        root = getattr(request, "root", None)
        if isinstance(root, InitializeRequest):
            capabilities = root.params.capabilities
            extensions = dict(getattr(capabilities, "extensions", None) or {})
            extensions[EXTENSION_ID] = dict(CLIENT_SETTINGS)
            capabilities.extensions = extensions
            # The protocol lets nobody cancel ``initialize``.
            return await super().send_request(request, *args, **kwargs)
        request_id = self._request_id
        try:
            return await super().send_request(request, *args, **kwargs)
        except asyncio.CancelledError:
            if not self.ended.is_set():
                self._give_up(request_id)
            raise

    async def _validate_tool_result(self, name: str, result: CallToolResult) -> None:
        # The tool has run by now, so whatever fails here is no reason to run it again.
        try:
            await super()._validate_tool_result(name, result)
        except Exception as exc:
            raise _InvalidAnswer(str(exc)) from exc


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


#: Package runners and the variable that moves their download cache. In the
#: sandbox the home directory is read-only, so ``npx -y pkg`` could not write
#: ~/.npm and the server never started; it gets a cache of its own in the
#: state directory instead, the one place it may write besides its folder.
_RUNNER_CACHE_VARS = {
    "npx": ("npm", "npm_config_cache"), "npm": ("npm", "npm_config_cache"),
    "pnpm": ("npm", "npm_config_cache"), "uvx": ("uv", "UV_CACHE_DIR"),
    "uv": ("uv", "UV_CACHE_DIR"), "bunx": ("bun", "BUN_INSTALL_CACHE_DIR"),
}


def _package_runner_cache(cmd: list[str]) -> dict[str, str]:
    """The cache variable and directory for a server started by a package
    runner, made if missing; empty for any other command."""
    if not cmd:
        return {}
    found = _RUNNER_CACHE_VARS.get(os.path.basename(str(cmd[0])))
    if found is None:
        return {}
    try:
        from openprogram.state.paths import get_state_dir
        cache = get_state_dir() / "mcp" / "cache" / found[0]
        cache.mkdir(parents=True, exist_ok=True)
    except Exception:  # noqa: BLE001 - the server starts with the default cache
        _log.debug("no package cache for the MCP server", exc_info=True)
        return {}
    return {found[1]: str(cache)}


#: Variables an MCP server started without the sandbox keeps beyond the
#: sandbox's own allowlist, as the other unsandboxed children do.
_UNSANDBOXED_PASS_ENV = (
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "http_proxy", "https_proxy", "all_proxy", "no_proxy",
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
        self._prompts_changed_callbacks: list[Callable[[list[dict]], Any]] = []
        self._resources_changed_callbacks: list[Callable[[list[dict]], Any]] = []
        self._resource_updated_callbacks: list[Callable[[str], Any]] = []
        self._task_status_callbacks: list[Callable[[dict[str, Any]], Any]] = []
        self._refresh_lock = asyncio.Lock()
        self._prompts_refresh_lock = asyncio.Lock()
        self._resources_refresh_lock = asyncio.Lock()
        self._inflight_calls: int = 0
        #: Tasks followed to their end: between two polls no request is under way.
        self._followed_tasks: int = 0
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
        #: Why it is not connected, in words a page may show (``disclosure``).
        self.error_detail: Optional[str] = None
        # Set while no session is open and the end of the last one is known.
        self._end_known = asyncio.Event()
        self._circuit_next_retry_at: float = 0.0
        self._session: Optional[ClientSession] = None
        self._session_generation: int = 0
        #: Set when the current session ends, with or without our doing.
        self._session_ended = asyncio.Event()
        self._connected_at: float = float("inf")
        self._health_checks: set[asyncio.Task] = set()
        #: What the server says about using its tools (``initialize``).
        self.instructions: str = ""
        #: The page the user signs in on, while a sign-in waits for them.
        self.sign_in_url: Optional[str] = None
        #: Takes the sign-in's answer while one waits (``answer_sign_in``).
        self._sign_in_answer: Any = None
        # The headers and sign-in of this connection's HTTP requests, the id
        # of its session, and the sessions of former connections in which a
        # task is asked for, by its id.
        self._http_request_auth: tuple[dict[str, str], Any] | None = None
        self._auth_storage_key: Optional[str] = None
        self._auth_token_fp: Optional[str] = None
        self._reauth_known: bool = False
        self._get_session_id: Optional[Callable[[], str | None]] = None
        self._protocol_version: str | int | None = None
        self._task_sessions: dict[str, ClientSession] = {}
        #: Whether this connection is the first of a server just added, so that
        #: cancelling its sign-in takes the server away again.
        self.newly_added = False
        #: Set when the last sign-in asked for has ended; None before the first.
        self._sign_in_over: Optional[asyncio.Event] = None
        #: ``start`` waits for the connection. Later ones are the client's own.
        self._starting = False
        #: ``prompts/list`` as last answered, for the slash commands of a server in standby.
        self.prompts: list[dict] = []
        #: ``resources/list`` as last answered, refreshed on ``notifications/resources/list_changed``.
        self.resources: list[dict] = []
        self._prompts_version: int = 0
        self._resources_version: int = 0
        self._prompts_stale: bool = False
        self._resources_stale: bool = False
        #: Whether the server runs a tool call as a task when asked to.
        self.serves_tasks: bool = False
        #: The loop that holds the connection; None before the first start.
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        #: The next request starts the server when it does not run.
        self._starts_on_request = False
        self._start_lock = asyncio.Lock()
        #: What a start from standby runs in: not the turn whose call caused it.
        self._start_context: Optional[contextvars.Context] = None
        self._ready = asyncio.Event()
        self._shutdown = asyncio.Event()
        self._warned_sandbox_fallback = False
        self._last_local_used_proxy = False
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

    @property
    def is_ready(self) -> bool:
        return self._session is not None and self.error is None

    @property
    def _running(self) -> bool:
        return self._supervisor_task is not None and not self._supervisor_task.done()

    @property
    def standby(self) -> bool:
        """Not running, its tools known: the next request starts it."""
        return self._starts_on_request and self.config.enabled and not self._running and self.error is None

    @property
    def starts_on_request(self) -> bool:
        """The next request starts the server when it does not run, also after a failed start."""
        return self._starts_on_request and self.config.enabled and self.error_kind != "needs_reauth"

    @property
    def reconnecting(self) -> bool:
        """The connection dropped and is being made again; the tools stay listed."""
        return bool(self.tools) and self._running and self.error_kind in ("transient", "circuit_open")

    def task_support(self, tool: Any) -> str:
        """``"required"`` or ``"optional"`` when ``tool`` can run as a task, else ``""``."""
        declared = getattr(getattr(tool, "execution", None), "taskSupport", None)
        return declared if self.serves_tasks and declared in ("required", "optional") else ""

    def enter_standby(self, tools: list[Tool], *, instructions: str = "", prompts: list[dict] | None = None,
                      serves_tasks: bool = False) -> None:
        """List ``tools``, known from an earlier run, without starting the server."""
        self._loop = asyncio.get_running_loop()
        self.tools = list(tools)
        self.instructions = instructions
        self.prompts = list(prompts or ())
        self.serves_tasks = serves_tasks
        self._start_on_request()

    def _start_on_request(self) -> None:
        from .oauth_flow import unattended
        self._start_context = contextvars.copy_context()
        self._start_context.run(unattended.set, True)
        self._starts_on_request = True

    def _on_own_loop(self) -> bool:
        return self._loop is None or self._loop is asyncio.get_running_loop()

    async def _on_session_loop(self, request: Callable[[], Any]) -> Any:
        """Carry out ``request`` on the session's loop and wait for it on this one."""
        if self._loop is None or not self._loop.is_running():
            raise self._connection_failure()
        return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(request(), self._loop))

    async def _wake(self) -> None:
        """Start a server in standby, or one whose last start failed."""
        self.touch()
        if not self._starts_on_request or (self._running and not self._shutdown.is_set()):
            return
        async with self._start_lock:
            if not self._starts_on_request or self._running or self.error_kind == "needs_reauth":
                return
            self._supervisor_task = None
            for event in (self._shutdown, self._reconnect_signal, self._ready, self._end_known):
                event.clear()
            self.error = self.error_kind = self.error_detail = None
            self._announce()
            await self.start()

    async def rest(self, idle_seconds: float) -> bool:
        """Stop the server if nothing used it for ``idle_seconds``; whether it was.

        Its tools stay listed and the next request starts it again. A server
        with a request under way, or one whose resource updates somebody
        listens to, is not idle.
        """
        if not self._on_own_loop():
            return await self._on_session_loop(lambda: self.rest(idle_seconds))
        async with self._start_lock:
            if (not self.is_ready or self._inflight_calls or self._followed_tasks or self._resource_updated_callbacks
                    or time.monotonic() - self.last_used_at < idle_seconds):
                return False
            self._start_on_request()
            # A request that arrives from here on waits for the lock and starts it again.
            await self._end_supervisor()
        self._announce()
        return True

    def touch(self) -> None:
        """Record recent client activity for idle lifecycle tracking."""
        self.last_used_at = time.monotonic()

    def on_tools_changed(self, callback: Callable[[list[Tool]], Any]) -> None:
        """Register a sync or async callback invoked after ``tools/list`` refresh."""
        self._tools_changed_callbacks.append(callback)

    def on_prompts_changed(self, callback: Callable[[list[dict]], Any]) -> None:
        """Register a sync or async callback invoked after ``prompts/list`` refresh."""
        self._prompts_changed_callbacks.append(callback)

    def on_resources_changed(self, callback: Callable[[list[dict]], Any]) -> None:
        """Register a sync or async callback invoked after ``resources/list`` refresh."""
        self._resources_changed_callbacks.append(callback)

    def on_resource_updated(self, callback: Callable[[str], Any]) -> None:
        """Register a sync or async callback invoked on ``notifications/resources/updated``."""
        self._resource_updated_callbacks.append(callback)

    def on_task_status(self, callback: Callable[[dict[str, Any]], Any]) -> None:
        """Register a sync or async callback invoked on ``notifications/tasks/status``."""
        self._task_status_callbacks.append(callback)

    async def _dispatch_callbacks(
        self,
        callbacks: list[Callable[[Any], Any]],
        arg: Any,
        label: str,
    ) -> None:
        for cb in list(callbacks):
            try:
                res = cb(arg)
                if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
                    await res
            except Exception:
                _log.debug("MCP %s callback failed for '%s'", label, self.config.name, exc_info=True)

    async def refresh_tools(self) -> list[Tool]:
        """Re-fetch ``tools/list`` on the live session and notify listeners."""
        if self._session is None:
            return list(self.tools)
        async with self._refresh_lock:
            if self._session is None:
                return list(self.tools)
            # Not one of the bounded calls: those may hold every place for minutes.
            snapshot = await asyncio.wait_for(
                _every_page(self._session.list_tools, "tools"), timeout=self.config.timeout_seconds)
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

    async def refresh_prompts(self) -> list[dict]:
        """Re-fetch ``prompts/list`` on the live session and notify listeners."""
        if not self._on_own_loop():
            return await self._on_session_loop(self.refresh_prompts)
        if self._session is None:
            self._prompts_stale = True
            return list(self.prompts)
        async with self._prompts_refresh_lock:
            if self._session is None:
                self._prompts_stale = True
                return list(self.prompts)
            self._prompts_stale = True
            try:
                prompts = await asyncio.wait_for(
                    _every_page(self._session.list_prompts, "prompts"),
                    timeout=self.config.timeout_seconds,
                )
            except Exception:  # noqa: BLE001 — server may lack capability or fail transiently
                _log.debug("prompts/list refresh failed for '%s'", self.config.name, exc_info=True)
                return list(self.prompts)
            snapshot = _format_prompts(prompts)
            self.prompts = snapshot
            self._prompts_stale = False
            self._prompts_version += 1
            self.touch()
        for cb in list(self._prompts_changed_callbacks):
            try:
                outcome = cb(list(snapshot))
                if asyncio.iscoroutine(outcome) or hasattr(outcome, "__await__"):
                    await outcome
            except Exception:  # noqa: BLE001
                _log.warning("on_prompts_changed callback failed for %s", self.config.name, exc_info=True)
        self._announce()
        return list(snapshot)

    async def refresh_resources(self) -> list[dict]:
        """Re-fetch ``resources/list`` on the live session and notify listeners."""
        if not self._on_own_loop():
            return await self._on_session_loop(self.refresh_resources)
        if self._session is None:
            self._resources_stale = True
            return list(self.resources)
        async with self._resources_refresh_lock:
            if self._session is None:
                self._resources_stale = True
                return list(self.resources)
            self._resources_stale = True
            try:
                resources = await asyncio.wait_for(
                    _every_page(self._session.list_resources, "resources"),
                    timeout=self.config.timeout_seconds,
                )
            except Exception:  # noqa: BLE001 — server may lack capability or fail transiently
                _log.debug("resources/list refresh failed for '%s'", self.config.name, exc_info=True)
                return list(self.resources)
            snapshot = _format_resources(resources)
            self.resources = snapshot
            self._resources_stale = False
            self._resources_version += 1
            self.touch()
        for cb in list(self._resources_changed_callbacks):
            try:
                outcome = cb(list(snapshot))
                if asyncio.iscoroutine(outcome) or hasattr(outcome, "__await__"):
                    await outcome
            except Exception:  # noqa: BLE001
                _log.warning("on_resources_changed callback failed for %s", self.config.name, exc_info=True)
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
        self._loop = asyncio.get_running_loop()
        self._starting = True
        supervisor = self._supervisor_task = asyncio.create_task(
            self._supervisor(),
            name=f"mcp-supervisor:{self.config.name}",
            context=None if self._start_context is None else self._start_context.copy(),
        )
        try:
            # Bound the wait so a hung subprocess / unresponsive server
            # doesn't pin worker startup.
            await self._wait_ready()
        except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
            # The supervisor owns the listener. A cancelled connect must not
            # leave it waiting for consent (or open a page after cancellation).
            if self._supervisor_task is supervisor:
                self._shutdown.set()
                self._supervisor_task = None
            if not supervisor.done():
                supervisor.cancel()
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await asyncio.wait_for(supervisor, timeout=2.0)
            if isinstance(exc, asyncio.CancelledError):
                raise
            self.error = (
                f"server did not become ready within "
                f"{self.config.timeout_seconds}s"
            )
            self.error_detail = self.error_detail or self.error
            self.error_kind = self.error_kind or "fatal"
            self._announce()
            return
        finally:
            self._starting = False

    async def _wait_ready(self) -> None:
        """Wait ``timeout_seconds`` at most until connected or failed.

        The time a user takes to sign in in the browser is not counted; it has
        its own limit.
        """
        if self._ready.is_set():
            return
        ready = asyncio.create_task(self._ready.wait())
        stopped = asyncio.create_task(self._shutdown.wait())
        waited_for: Optional[asyncio.Event] = None
        try:
            while True:
                await asyncio.wait({ready, stopped}, timeout=self.config.timeout_seconds,
                                   return_when=asyncio.FIRST_COMPLETED)
                if ready.done():
                    return
                sign_in = self._sign_in_over
                if stopped.done() or sign_in is None or sign_in is waited_for:
                    raise asyncio.TimeoutError
                waited_for = sign_in
                await sign_in.wait()
        finally:
            ready.cancel()
            stopped.cancel()

    def answer_sign_in(self, address: str) -> None:
        """Finish the waiting sign-in with the address the user's browser ended
        on: its redirect goes to this computer, which a browser on another one
        does not reach. ``ValueError`` says why the address is no answer."""
        from .oauth_flow import ALREADY_ENDED, answer_query

        waiting = self._sign_in_answer
        reason = ALREADY_ENDED if waiting is None else waiting.take(answer_query(address))
        if reason:
            raise ValueError(reason)

    def _announce(self) -> None:
        """Tell the open MCP pages this server's status changed."""
        signal("mcp", self.config.name)

    async def stop(self) -> None:
        """Trigger shutdown and wait for the supervisor to clean up."""
        if self._loop is not None and self._loop.is_running() and not self._on_own_loop():
            return await self._on_session_loop(self.stop)
        self._starts_on_request = False
        await self._end_supervisor()

    async def _end_supervisor(self) -> None:
        self._shutdown.set()
        task = self._supervisor_task
        if task is not None:
            if self.sign_in_url is not None:
                task.cancel()  # it waits for the user, not for the shutdown
            try:
                await asyncio.wait_for(task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                task.cancel()
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=2.0)
            finally:
                if self._supervisor_task is task:
                    self._supervisor_task = None

    # -- resources / prompts (MCP protocol primitives besides tools) --

    async def list_resources(self) -> list[dict]:
        """Server's resources/list response, flattened to dict list.

        Returns ``[]`` (not error) for servers that don't expose any
        resources, so the listing tool can join across N servers
        without each having to support resources.
        """
        if not self._on_own_loop():
            return await self._on_session_loop(self.list_resources)
        await self._wake()
        if self._session is None:
            raise self._connection_failure()
        try:
            resources = await asyncio.wait_for(
                _every_page(self._session.list_resources, "resources"),
                timeout=self.config.timeout_seconds,
            )
        except Exception:  # noqa: BLE001 — servers without capability or timed out
            return []
        self.resources = _format_resources(resources)
        self._resources_stale = False
        self._resources_version += 1
        return list(self.resources)

    async def _answer(self, session: ClientSession, op_fn: Callable[[ClientSession], Any],
                      limit: float, heard: list[float]) -> Any:
        """The answer to one request, or what is known about its absence.

        ``limit`` counts from the last sign of the server: ``heard`` holds
        when the request went out or its last progress arrived.
        """
        ended = self._session_ended
        answer = asyncio.ensure_future(op_fn(session))
        gone = asyncio.ensure_future(ended.wait())
        heard[:] = [time.monotonic()]
        try:
            while True:
                left = heard[0] + limit - time.monotonic()
                if left <= 0:
                    raise _ServerSilent(f"no answer within {limit:g} s")
                await asyncio.wait({answer, gone}, timeout=left, return_when=asyncio.FIRST_COMPLETED)
                if answer.done():
                    return answer.result()
                if gone.done():
                    raise _ConnectionLost("the connection ended before the server answered")
        finally:
            for task in (answer, gone):
                if not task.done():
                    task.cancel()
            await asyncio.gather(answer, gone, return_exceptions=True)

    async def _run_with_reconnect(
        self,
        op_fn: Callable[[ClientSession], Any],
        *,
        repeatable: bool = True,
        limit: float | None = None,
        heard: list[float] | None = None,
    ):
        """One request, sent again at most once and only when that is safe.

        A request that was refused is sent again on a new connection. One
        whose connection ended is, only if it is ``repeatable``: it changes
        nothing, or the same a second time. One without an answer in time
        (``limit`` seconds of silence) never is.
        """
        if not self._on_own_loop():
            return await self._on_session_loop(lambda: self._run_with_reconnect(
                op_fn, repeatable=repeatable, limit=limit, heard=heard))
        await self._wake()
        limit = float(self.config.timeout_seconds if limit is None else limit)
        for attempt in range(2):
            if self.error_kind == "circuit_open":
                probe_timeout = (min(15.0, max(3.0, float(self.config.timeout_seconds)))
                                 if time.monotonic() >= self._circuit_next_retry_at else 0.0)
            elif self._supervisor_task is not None and not self._supervisor_task.done():
                probe_timeout = _RECONNECT_WAIT_SECONDS  # it connects again
            else:
                probe_timeout = 0.0
            await self._await_session_ready(timeout=probe_timeout)
            session = self._session
            stale_generation = self._session_generation
            if session is None:
                raise self._connection_failure()
            try:
                self.touch()
                self._inflight_calls += 1
                async with self._call_sem:
                    if self._session is not session:
                        # Another connection was made while this call waited for its place.
                        raise ClosedResourceError
                    return await self._answer(session, op_fn, limit, heard if heard is not None else [])
            except Exception as e:  # noqa: BLE001
                kind = _failure_kind(e)
                failure = e
            finally:
                self._inflight_calls = max(0, self._inflight_calls - 1)
                self.touch()
            if kind == _SILENT:
                self._check_health(session, stale_generation)
                raise MCPCallUnanswered(
                    f"the server gave no answer within {limit:g} s and was told to stop. "
                    "The request may have been carried out; it was not sent again.") from None
            if kind in (_REFUSED, _LOST):
                has_supervisor = self._supervisor_task is not None and not self._supervisor_task.done()
                self._signal_reconnect(expected_generation=stale_generation)
                if attempt == 0 and (kind == _REFUSED or repeatable):
                    await self._await_session_ready(
                        timeout=_RECONNECT_WAIT_SECONDS,
                        after_generation=stale_generation if has_supervisor else None,
                    )
                    continue
                if kind == _LOST:
                    why = await self._why_it_ended() if has_supervisor else ""
                    raise MCPCallUnanswered(
                        f"the connection to the server ended before it answered{why}. "
                        "The request may have been carried out; it was not sent again.") from None
            if self.config.is_remote:
                raise RuntimeError(_supervisor_error(self.config, failure)) from None
            raise failure
        raise RuntimeError("unreachable")

    async def _why_it_ended(self) -> str:
        """``": HTTP 503 Service Unavailable (origin)"``, or nothing when the
        connection ended without a reason. The supervisor learns it a moment
        after the request does."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._end_known.wait(), timeout=1.0)
        return f": {self.error_detail}" if self._end_known.is_set() and self.error_detail else ""

    def _check_health(self, session: ClientSession, generation: int) -> None:
        """After a request without an answer: a server that does not answer a
        ping either is connected again, one that does keeps its other calls."""
        if not hasattr(session, "send_ping"):
            return

        async def check() -> None:
            try:
                await asyncio.wait_for(session.send_ping(), timeout=10.0)
            except Exception:
                _log.info("'%s' does not answer; reconnecting", self.config.name)
                self._signal_reconnect(expected_generation=generation)

        task = asyncio.create_task(check(), name=f"mcp-health:{self.config.name}")
        self._health_checks.add(task)
        task.add_done_callback(self._health_checks.discard)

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
        if not self._on_own_loop():
            return await self._on_session_loop(self.list_prompts)
        await self._wake()
        if self._session is None:
            raise self._connection_failure()
        try:
            prompts = await asyncio.wait_for(
                _every_page(self._session.list_prompts, "prompts"),
                timeout=self.config.timeout_seconds,
            )
        except Exception:  # noqa: BLE001
            return []
        self.prompts = _format_prompts(prompts)
        self._prompts_stale = False
        self._prompts_version += 1
        return list(self.prompts)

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

    async def call_tool(self, tool_name: str, arguments: Optional[dict], *,
                        on_progress: Callable[..., Awaitable[None]] | None = None) -> CallToolResult:
        """Dispatch a ``tools/call``.

        The server may take ``tool_timeout_seconds`` between two signs of
        life; a progress notification is one. A call whose connection ended
        is sent again only when the server declares the tool as read-only or
        idempotent. ``on_progress`` hears every notification, on the loop
        that called. A tool that runs only as a task is followed to its end.
        """
        heard: list[float] = []
        caller = asyncio.get_running_loop()

        async def progressed(progress: float, total: float | None, message: str | None) -> None:
            heard[:] = [time.monotonic()]
            if on_progress is None:
                return
            if caller is asyncio.get_running_loop():
                await on_progress(progress, total, message)
            elif caller.is_running():
                asyncio.run_coroutine_threadsafe(on_progress(progress, total, message), caller)

        if self.task_support(self._tool(tool_name)) == "required":
            async def said(_status: str, message: str | None) -> None:
                if message:
                    await progressed(0, None, message)

            return await self.call_tool_task(tool_name, arguments, timeout_s=math.inf, on_status=said)

        return await self._run_with_reconnect(
            lambda session: session.call_tool(
                tool_name, arguments=arguments or {}, progress_callback=progressed),
            repeatable=self._declared_repeatable(tool_name),
            limit=self.config.call_limit_seconds,
            heard=heard,
        )

    def _tool(self, tool_name: str) -> Optional[Tool]:
        return next((tool for tool in self.tools if tool.name == tool_name), None)

    def _declared_repeatable(self, tool_name: str) -> bool:
        annotations = getattr(self._tool(tool_name), "annotations", None)
        return (getattr(annotations, "readOnlyHint", None) is True
                or getattr(annotations, "idempotentHint", None) is True)

    async def subscribe_resource(self, uri: str) -> None:
        """Subscribe to change notifications for resource ``uri``."""
        target = AnyUrl(str(uri))
        await self._run_with_reconnect(lambda session: session.subscribe_resource(target))

    async def unsubscribe_resource(self, uri: str) -> None:
        """Unsubscribe from change notifications for resource ``uri``."""
        target = AnyUrl(str(uri))
        await self._run_with_reconnect(lambda session: session.unsubscribe_resource(target))

    async def get_task(self, task_id: str) -> Any:
        """Fetch current MCP 2025-11-25 task status (``tasks/get``)."""
        req = ClientRequest(GetTaskRequest(params=GetTaskRequestParams(taskId=str(task_id))))
        return await self._ask_of_task(task_id, lambda session: session.send_request(req, GetTaskResult))

    async def _ask_of_task(self, task_id: str, op_fn: Callable[[ClientSession], Any],
                           limit: float | None = None) -> Any:
        """One request about a task, in the session it is asked in at present."""
        kept = self._task_sessions.get(task_id)
        if kept is None:
            return await self._run_with_reconnect(op_fn, limit=limit)
        try:
            return await self._answer(kept, op_fn, float(limit or self.config.timeout_seconds), [])
        except Exception as exc:  # noqa: BLE001
            kind = _failure_kind(exc)
            if kind == _REFUSED and isinstance(exc, McpError):
                raise RuntimeError("the server has ended the session this task belongs to") from None
            if kind == _ANSWERED and not isinstance(exc, httpx.HTTPError):
                raise RuntimeError(_supervisor_error(self.config, exc)) from None
            raise MCPCallUnanswered("the server gave no answer about the task") from None

    async def list_tasks(self, cursor: Optional[str] = None) -> Any:
        """List MCP 2025-11-25 server tasks visible to this session (``tasks/list``)."""
        params = PaginatedRequestParams(cursor=cursor) if cursor is not None else None
        req = ClientRequest(ListTasksRequest(params=params))
        return await self._run_with_reconnect(
            lambda session: session.send_request(req, ListTasksResult),
        )

    async def cancel_task(self, task_id: str, *, session_id: str | None = None) -> Any:
        """Cancel an active MCP 2025-11-25 task (``tasks/cancel``), created in ``session_id``."""
        req = ClientRequest(CancelTaskRequest(params=CancelTaskRequestParams(taskId=str(task_id))))

        async def cancel() -> Any:
            return await self._ask_of_task(task_id, lambda session: session.send_request(req, CancelTaskResult))

        try:
            return await cancel()
        except Exception as exc:  # noqa: BLE001
            if unreachable(exc) or not self._is_former_session(session_id) or task_id in self._task_sessions:
                raise
        async with self._in_former_session(task_id, session_id):
            return await cancel()

    @property
    def session_id(self) -> str | None:
        """The id the server gave this connection's session; None without one."""
        return self._get_session_id() if self._get_session_id is not None and self._session is not None else None

    def _is_former_session(self, session_id: str | None) -> bool:
        return bool(session_id) and self._http_request_auth is not None and session_id != self.session_id

    @contextlib.asynccontextmanager
    async def _in_former_session(self, task_id: str, session_id: str):
        """Ask for ``task_id`` in the session that created it.

        A server without accounts tells its clients apart by their session,
        and a task is known in its own session alone. That session goes on at
        the server when a connection ends, and its id continues it.

        What the block raises leaves as it is. A failure of the connection is
        :class:`MCPCallUnanswered`: the transport reports it in an exception
        group, with the server's whole address in the text.
        """
        headers, auth = self._http_request_auth
        factory = self._managed_http_client_factory()
        managed = factory(
            headers={**headers, "Mcp-Session-Id": session_id,
                     "Mcp-Protocol-Version": str(self._protocol_version or LATEST_PROTOCOL_VERSION)},
            auth=auth, timeout=self.config.timeout_seconds)
        raised: Exception | None = None
        try:
            async with (managed, _modern_streamable_http_client(self.config.url, http_client=managed) as (read, write, _id),
                        ClientSession(read, write) as session):
                self._task_sessions[task_id] = session
                try:
                    yield
                except Exception as exc:
                    raised = exc
                    raise
                finally:
                    del self._task_sessions[task_id]
        except Exception:  # noqa: BLE001
            if raised is not None:
                raise raised from None
            raise MCPCallUnanswered("the server gave no answer about the task") from None

    async def get_task_result(self, task_id: str, *, limit: float | None = None) -> CallToolResult:
        """The tool result of an MCP task (``tasks/result``); the server answers
        once the task has ended, within ``limit`` seconds."""
        from mcp.types import (
            ClientRequest,
            GetTaskPayloadRequest,
            GetTaskPayloadRequestParams,
            GetTaskPayloadResult,
        )

        req = ClientRequest(GetTaskPayloadRequest(params=GetTaskPayloadRequestParams(taskId=str(task_id))))
        raw = await self._ask_of_task(
            task_id, lambda session: session.send_request(req, GetTaskPayloadResult), limit)
        dumped = raw.model_dump(by_alias=True, mode="json", exclude_none=True)
        return CallToolResult.model_validate(dumped)

    async def call_tool_task(
        self,
        tool_name: str,
        arguments: Optional[dict] = None,
        *,
        ttl_ms: Optional[int] = None,
        poll_interval_s: float = 0.5,
        timeout_s: Optional[float] = None,
        on_created: Optional[Callable[[str], None]] = None,
        on_status: Optional[Callable[[str, Optional[str]], Awaitable[None]]] = None,
    ) -> CallToolResult:
        """Invoke a tool as an MCP 2025-11-25 durable task and poll until terminal.

        ``on_created`` is given the task's id, by which :meth:`follow_task`
        finds it again; ``on_status`` hears each state and its message.
        """
        created = await self.start_tool_task(tool_name, arguments, ttl_ms=ttl_ms)
        if on_created is not None:
            on_created(created.taskId)
        return await self.follow_task(
            created.taskId, first=created, poll_interval_s=poll_interval_s, on_status=on_status,
            timeout_s=timeout_s if timeout_s is not None else max(30.0, float(self.config.timeout_seconds)))

    async def start_tool_task(
        self, tool_name: str, arguments: Optional[dict] = None, *, ttl_ms: Optional[int] = None,
    ) -> Any:
        """Have the server run a tool as a task; the task as it was created."""
        from mcp.types import (
            CallToolRequest,
            CallToolRequestParams,
            ClientRequest,
            CreateTaskResult,
            TaskMetadata,
        )

        req = ClientRequest(
            CallToolRequest(
                params=CallToolRequestParams(
                    name=tool_name,
                    arguments=arguments or {},
                    task=TaskMetadata(ttl=_TASK_TTL_MS if ttl_ms is None else ttl_ms),
                )
            )
        )
        created = await self._run_with_reconnect(
            lambda session: session.send_request(
                req,
                CreateTaskResult,
            ),
            repeatable=self._declared_repeatable(tool_name),
            limit=self.config.call_limit_seconds,
        )
        return created.task

    async def follow_task(
        self,
        task_id: str,
        *,
        first: Any = None,
        poll_interval_s: float = 0.5,
        timeout_s: float = math.inf,
        on_status: Optional[Callable[[str, Optional[str]], Awaitable[None]]] = None,
        unreachable_s: float = _TASK_UNREACHABLE_SECONDS,
        session_id: str | None = None,
    ) -> CallToolResult:
        """Poll the task ``task_id`` until it ends and give its result.

        ``first`` is what is known of it already. A server out of reach is
        asked again for ``unreachable_s``: the task goes on there. One that
        does not know the task in this connection's session is asked in
        ``session_id``, which created it.
        """
        self._followed_tasks += 1
        try:
            if first is None and self._is_former_session(session_id):
                try:
                    first = await self.get_task(task_id)
                except Exception as exc:  # noqa: BLE001
                    if unreachable(exc):
                        raise
                    async with self._in_former_session(task_id, session_id):
                        return await self._until_task_ends(
                            task_id, None, poll_interval_s, float(timeout_s), on_status, unreachable_s)
            return await self._until_task_ends(
                task_id, first, poll_interval_s, float(timeout_s), on_status, unreachable_s)
        finally:
            self._followed_tasks -= 1

    async def _until_task_ends(
        self, task_id: str, first: Any, poll_interval_s: float, timeout_s: float,
        on_status: Optional[Callable[[str, Optional[str]], Awaitable[None]]], unreachable_s: float,
    ) -> CallToolResult:
        from mcp.types import TextContent

        deadline = time.monotonic() + timeout_s
        latest = first if first is not None else await self.get_task(task_id)
        unreachable_since: float | None = None
        while True:
            status, status_msg = latest.status, latest.statusMessage
            if on_status is not None:
                await on_status(status, status_msg)
            if status not in ("working", "input_required"):
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"MCP task {task_id} timed out in state {status}")
            if status == "input_required":
                # The server asks its question while somebody waits for the result.
                return await self.get_task_result(task_id, limit=min(remaining, 24 * 3600.0))
            interval = (float(latest.pollInterval) / 1000.0) if latest.pollInterval else float(poll_interval_s)
            await asyncio.sleep(min(remaining, min(5.0, max(0.1, interval))))
            try:
                latest = await self.get_task(task_id)
                unreachable_since = None
            except Exception as exc:  # noqa: BLE001
                now = time.monotonic()
                unreachable_since = now if unreachable_since is None else unreachable_since
                if not unreachable(exc) or now - unreachable_since >= unreachable_s:
                    raise

        if status == "cancelled":
            raise RuntimeError(f"MCP task {task_id} was cancelled: {status_msg or ''}".strip())
        if status == "failed":
            try:
                return await self.get_task_result(task_id)
            except Exception:
                return CallToolResult(
                    content=[TextContent(type="text", text=str(status_msg or f"MCP task {task_id} failed"))],
                    isError=True,
                )
        return await self.get_task_result(task_id)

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
            if self.error_kind in ("needs_reauth", "fatal") or (
                    self._shutdown.is_set() and not self._starts_on_request):
                raise self._connection_failure()  # nobody makes this connection again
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
        connecting = self._supervisor_task is not None and not self._supervisor_task.done()
        if expected_generation is not None and connecting and self._session is None:
            return  # it is being made again; a second signal would end the new connection
        if connecting:
            self._session = None
            self._ready.clear()
        self._reconnect_signal.set()

    def _record_reauth_required(self, exc: BaseException) -> None:
        """Record ``mcp_reauthentication_required`` cleanly without a noisy traceback."""
        self.error = "mcp_reauthentication_required"
        self.error_kind = "needs_reauth"
        self.error_detail = sign_in_detail(exc)
        already_known = bool(getattr(self, "_reauth_known", False))
        if type(exc).__name__ == "SignInNeeded" and self._auth_storage_key and self._auth_token_fp:
            _reauth_needed[self._auth_storage_key] = self._auth_token_fp
            if not already_known:
                try:
                    from .token_storage import FileTokenStorage

                    FileTokenStorage(self.config.name).mark_reauth_needed(
                        self._auth_token_fp, reason=self.error_detail,
                    )
                except Exception:
                    _log.debug("failed to persist needs_reauth for '%s'", self.config.name, exc_info=True)
        if already_known:
            _log.debug(
                "'%s' still requires re-authentication (%s)",
                self.config.name,
                self.error_detail or self.error,
            )
        else:
            _log.info(
                "'%s' requires re-authentication (%s)",
                self.config.name,
                self.error_detail or self.error,
            )
        self._end_known.set()
        self._ready.set()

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

        first_generation = self._session_generation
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
                self.error_detail = None
                self._end_known.set()
                continue
            except asyncio.CancelledError:
                raise
            except _REAUTH_ERRORS as exc:
                # refresh_token rejected, dynamic client registration
                # rejected — the user must clear tokens and walk the
                # OAuth flow again. Stop retrying.
                self._record_reauth_required(exc)
                return
            except Exception as exc:  # noqa: BLE001
                # Judge the error a TaskGroup wrapped, not the group around it.
                exc = _leaf_exception(exc)
                if _REAUTH_ERRORS and isinstance(exc, _REAUTH_ERRORS):
                    self._record_reauth_required(exc)
                    return
                self.error_detail = status_detail(self.config, exc)
                self._end_known.set()
                if (self._ready.is_set() and self._session is not None) or self._session_generation > first_generation:
                    ever_healthy = True
                self._session = None
                if time.monotonic() - self._connected_at >= _STABLE_SECONDS:
                    # It worked for a while: this is a new failure, not one more of the last.
                    attempt = 0
                    backoff = self._reconnect_backoff_s
                self._connected_at = float("inf")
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
                    self._ready.clear()  # a request waits for the next connection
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
                # Local missing binary or required unavailable sandbox cannot self-heal without config change.
                from openprogram.host.sandbox import SandboxUnavailable

                if self.config.type == LOCAL and isinstance(exc, SandboxUnavailable):
                    self._last_error = _supervisor_error(self.config, exc)
                    self.error = "mcp_sandbox_unavailable"
                    self.error_kind = "fatal"
                    self._ready.set()
                    return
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
        from openprogram.host import sandbox
        from openprogram.host.sandbox.network_policy import parse_domains
        from openprogram.host.sandbox.network_runner import DomainProxy

        forced = self.force_sandbox and sandbox.unavailable_reason() is None
        eff_mode = SANDBOX_REQUIRED if forced else self.config.sandbox
        proxy: DomainProxy | None = None
        proxy_port: int | None = None
        proxy_url: str | None = None
        proxy_socket: str | None = None
        proxy_token: str | None = None
        if eff_mode != SANDBOX_OFF and self.config.network_domains:
            if sys.platform == "darwin" and sandbox.unavailable_reason() is None:
                parsed = parse_domains({d: "allow" for d in self.config.network_domains})
                if parsed:
                    token = secrets.token_urlsafe(32)
                    proxy = DomainProxy(parsed, token)
                    proxy_port = await proxy.start()
                    proxy_url = f"http://openprogram:{token}@127.0.0.1:{proxy_port}"
            elif sys.platform.startswith("linux") and sandbox.bubblewrap_unavailable_reason() is None:
                parsed = parse_domains({d: "allow" for d in self.config.network_domains})
                if parsed:
                    token = secrets.token_urlsafe(32)
                    proxy = DomainProxy(parsed, token)
                    proxy_socket = await proxy.start_unix()
                    proxy_token = token
        try:
            params = self._local_parameters(
                proxy_port=proxy_port,
                proxy_url=proxy_url,
                proxy_socket=proxy_socket,
                proxy_token=proxy_token,
            )
        except BaseException:
            if proxy is not None:
                with contextlib.suppress(Exception):
                    await proxy.close()
            raise
        if proxy is not None and not self._last_local_used_proxy:
            # Fallback to unsandboxed occurred — close unused proxy before launching session.
            with contextlib.suppress(Exception):
                await proxy.close()
            proxy = None
        try:
            async with stdio_client(params) as (read, write):
                await self._run_session(read, write)
        finally:
            if proxy is not None:
                with contextlib.suppress(Exception):
                    await proxy.close()

    @staticmethod
    def _build_resource_quotas(raw_quotas: dict[str, int] | None):
        from openprogram.host.sandbox.native_isolation import SandboxResourceQuotas, parse_resource_quotas

        if not raw_quotas:
            return parse_resource_quotas(None)
        mem_mb = raw_quotas.get("max_memory_mb")
        cpu_s = raw_quotas.get("max_cpu_seconds")
        nproc = raw_quotas.get("max_processes")
        fsize_mb = raw_quotas.get("max_file_size_mb")
        return SandboxResourceQuotas(
            max_memory_bytes=(int(mem_mb) * 1024 * 1024) if mem_mb and int(mem_mb) > 0 else None,
            max_cpu_seconds=int(cpu_s) if cpu_s and int(cpu_s) > 0 else None,
            max_processes=max(1, int(nproc)) if nproc and int(nproc) > 0 else None,
            max_file_size_bytes=(int(fsize_mb) * 1024 * 1024) if fsize_mb and int(fsize_mb) > 0 else None,
        )

    @staticmethod
    def _wrap_command_with_quotas(command: str, quotas: Any) -> str:
        if sys.platform == "win32" or quotas is None:
            return command
        cmds: list[str] = []
        if getattr(quotas, "max_cpu_seconds", None):
            cmds.append(f"{{ ulimit -t {int(quotas.max_cpu_seconds)} 2>/dev/null || true; }}")
        if getattr(quotas, "max_memory_bytes", None):
            kb = max(1024, int(quotas.max_memory_bytes) // 1024)
            cmds.append(f"{{ ulimit -v {kb} 2>/dev/null || true; }}")
        if getattr(quotas, "max_processes", None):
            cmds.append(f"{{ ulimit -u {int(quotas.max_processes)} 2>/dev/null || true; }}")
        if getattr(quotas, "max_file_size_bytes", None):
            blocks = max(1, int(quotas.max_file_size_bytes) // 512)
            cmds.append(f"{{ ulimit -f {blocks} 2>/dev/null || true; }}")
        if not cmds:
            return command
        return "; ".join([*cmds, f"exec {command}"])

    @staticmethod
    def _filter_config_env(raw_env: dict[str, str], *, block_proxy_keys: bool = False) -> dict[str, str]:
        return {
            str(k): str(v)
            for k, v in raw_env.items()
            if str(k) not in _DANGEROUS_MCP_ENV_KEYS
            and not (block_proxy_keys and str(k) in _PROXY_ENV_KEYS)
        }

    def _require_executable(self, cmd: list[str]) -> None:
        """Fail as an unsandboxed launch does when the server's command is missing.

        Under the sandbox a server starts through ``/bin/bash -c``, where a missing
        command only closes the connection (``McpError: Connection closed``). The
        supervisor treats FileNotFoundError as a configuration error that retrying
        cannot fix, and the person reads which command was not found.
        """
        exe = str(cmd[0]) if cmd else ""
        if os.sep in exe or (os.altsep and os.altsep in exe):
            path = exe if os.path.isabs(exe) else os.path.join(self._folder or os.getcwd(), exe)
            found = os.path.isfile(path) and os.access(path, os.X_OK)
        else:
            search = (self.config.env or {}).get("PATH") or os.environ.get("PATH")
            found = bool(exe) and shutil.which(exe, path=search) is not None
        if not found:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), exe)

    @property
    def _folder(self) -> str | None:
        """The folder a local server starts in; None is this process's own."""
        return self.sandbox_cwd or self.config.cwd or None

    def _log_launch(self, sandbox: str) -> None:
        """Note a start. The arguments stay out: one can be a key, a token or a
        password, and no rule tells which."""
        program, *arguments = self.config.command
        _log.info("'%s' local launch program=%s arguments=%d env_keys=%s sandbox=%s",
                  self.config.name, os.path.basename(program), len(arguments), sorted(self.config.env), sandbox)

    def _unsandboxed_local_parameters(self, sandbox_mod: Any) -> StdioServerParameters:
        cmd = self.config.command
        self._last_local_used_proxy = False
        # Outside the sandbox the server runs as an ordinary program: it keeps
        # what Windows gives every program and the user's proxy, and still
        # loses anything whose name reads as a credential.
        pass_env = _UNSANDBOXED_PASS_ENV
        if sys.platform == "win32":
            from openprogram.host._platform.environment import WINDOWS_SYSTEM_VARIABLES
            pass_env += tuple(WINDOWS_SYSTEM_VARIABLES)
        policy = sandbox_mod.SandboxPolicy(pass_env=pass_env)
        safe_base_env = sandbox_mod.child_env(policy, dict(os.environ))
        safe_cfg_env = self._filter_config_env(self.config.env)
        return StdioServerParameters(
            command=cmd[0],
            args=cmd[1:],
            env={**safe_base_env, **safe_cfg_env},
            cwd=self._folder,
        )

    def _local_parameters(
        self,
        *,
        proxy_port: int | None = None,
        proxy_url: str | None = None,
        proxy_socket: str | None = None,
        proxy_token: str | None = None,
    ) -> StdioServerParameters:
        from openprogram.host import sandbox
        from openprogram.host.backend.local import _invocation
        from openprogram.host.sandbox.network_policy import parse_domains

        cmd = self.config.command
        if self._folder and not os.path.isdir(self._folder):
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), self._folder)
        self._require_executable(cmd)
        # A test runs in the sandbox where this computer has one, and otherwise as the saved server will.
        forced = self.force_sandbox and sandbox.unavailable_reason() is None
        eff_mode = SANDBOX_REQUIRED if forced else self.config.sandbox
        if eff_mode == SANDBOX_OFF and not self.config.network_domains:
            params = self._unsandboxed_local_parameters(sandbox)
            self._log_launch("off")
            return params

        parsed_domains = (
            parse_domains({d: "allow" for d in self.config.network_domains})
            if self.config.network_domains
            else None
        )
        eff_cwd = self._folder or os.getcwd()
        extra_roots = list(self.config.writable_roots)
        if self.sandbox_cwd and self.sandbox_cwd not in extra_roots:
            extra_roots.append(self.sandbox_cwd)
        runner_env = _package_runner_cache(cmd)
        for cache in runner_env.values():
            if cache not in extra_roots:
                extra_roots.append(cache)

        try:
            reason = sandbox.unavailable_reason()
            if reason is not None:
                raise sandbox.SandboxUnavailable(f"MCP sandbox unavailable: {reason}")

            if forced:
                base_policy = sandbox.resolve_policy(session_enabled=True) or sandbox.SandboxPolicy()
                merged_roots = tuple(dict.fromkeys([*base_policy.writable_roots, *extra_roots]))
                policy = replace(
                    base_policy,
                    writable_roots=merged_roots,
                    network=bool(parsed_domains is not None or base_policy.network),
                    network_domains=parsed_domains if parsed_domains is not None else base_policy.network_domains,
                )
            else:
                policy = sandbox.SandboxPolicy(
                    writable_roots=tuple(dict.fromkeys(extra_roots)),
                    network=True,
                    network_domains=parsed_domains,
                )

            quotas = self._build_resource_quotas(self.config.resource_quotas)
            command = self._wrap_command_with_quotas(shlex.join(cmd), quotas)
            proxy_env: dict[str, str] = {}

            if proxy_port is not None and proxy_url and parsed_domains is not None:
                if sys.platform != "darwin":
                    raise sandbox.SandboxUnavailable("network domain restrictions require macOS Seatbelt proxy confinement")
                from openprogram.host.sandbox.network_runner import proxy_env_vars

                profile = sandbox._seatbelt_profile(os.path.realpath(eff_cwd), policy, proxy_port=proxy_port)
                args: list[str] | str = ["/usr/bin/sandbox-exec", "-p", profile, "/bin/bash", "-c", command]
                use_shell = False
                env = sandbox.child_env(policy, dict(os.environ))
                proxy_env = proxy_env_vars(proxy_url)
                self._last_local_used_proxy = True
            elif proxy_socket is not None and proxy_token and parsed_domains is not None:
                if not sys.platform.startswith("linux"):
                    raise sandbox.SandboxUnavailable(
                        "network domain UDS proxy confinement requires Linux bubblewrap"
                    )
                bwrap_err = sandbox.bubblewrap_unavailable_reason()
                if bwrap_err is not None:
                    raise sandbox.SandboxUnavailable(
                        f"network domain restrictions on Linux require bubblewrap: {bwrap_err}"
                    )
                from openprogram.host.sandbox.network_runner import SANDBOX_PROXY_TOKEN_ENV

                real_cwd = os.path.realpath(eff_cwd)
                raw_args = sandbox._bwrap_args(
                    command,
                    real_cwd,
                    policy,
                    proxy_socket=proxy_socket,
                )
                record = sandbox._watch_repository(real_cwd, policy)
                args = sandbox._watched(raw_args, record)
                use_shell = False
                env = sandbox.child_env(policy, dict(os.environ))
                proxy_env = {SANDBOX_PROXY_TOKEN_ENV: proxy_token}
                self._last_local_used_proxy = True
            else:
                self._last_local_used_proxy = False
                args, use_shell, env, _sandboxed = _invocation(
                    command,
                    cwd=eff_cwd,
                    policy=policy,
                )
                if use_shell or not isinstance(args, list) or not args:
                    raise RuntimeError("MCP sandbox did not return fixed argv")

            safe_config_env = self._filter_config_env(
                self.config.env,
                block_proxy_keys=bool(proxy_env or parsed_domains is not None),
            )
            if forced:
                # A one-shot test gets only the variables the session's policy
                # lets any sandboxed child have: no credentials from the form.
                safe_config_env = sandbox.child_env(policy, safe_config_env)
            merged_env = {**(env or {}), **runner_env, **safe_config_env, **proxy_env}
            params = StdioServerParameters(
                command=args[0],
                args=args[1:],
                env=merged_env,
                cwd=self._folder,
            )
            self._log_launch("forced" if forced else eff_mode)
            return params
        except sandbox.SandboxUnavailable as exc:
            self._last_local_used_proxy = False
            if eff_mode == SANDBOX_REQUIRED or parsed_domains is not None:
                raise
            if not self._warned_sandbox_fallback:
                self._warned_sandbox_fallback = True
                _log.warning(
                    "MCP server '%s' sandbox=%s unavailable (%s); falling back to unsandboxed launch",
                    self.config.name, eff_mode, exc,
                )
            return self._unsandboxed_local_parameters(sandbox)

    async def _run_http(self) -> None:
        headers, auth = await self._build_remote_auth()
        self._http_request_auth = (headers, auth) if _modern_streamable_http_client is not None else None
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
                ) as (read, write, self._get_session_id):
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
                # One response is a whole call, or with SSE the whole connection:
                # a deadline on it would cut both. Whoever waits has a limit.
                overall_timeout=math.inf,
            )
            if headers:
                client.headers.update(headers)
            if timeout is not None:
                # The SDK hands its SSE client a complete ``httpx.Timeout``.
                if isinstance(timeout, httpx.Timeout):
                    timeout = timeout.connect
                elif isinstance(timeout, datetime.timedelta):
                    timeout = timeout.total_seconds()
                # A server that works sends nothing meanwhile, so silence on the
                # socket ends nothing: ``_answer`` limits a request, and a ping
                # finds a connection that is gone.
                client.timeout = httpx.Timeout(timeout, read=None)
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
                return

            is_prompts_changed = method == "notifications/prompts/list_changed" or (
                _PromptListChangedNotification is not None
                and isinstance(root, _PromptListChangedNotification)
            )
            if is_prompts_changed:
                self._prompts_stale = True
                task = asyncio.create_task(
                    self.refresh_prompts(),
                    name=f"mcp-refresh-prompts:{server_name}",
                )
                refresh_tasks.add(task)
                task.add_done_callback(refresh_tasks.discard)
                return

            is_resources_changed = method == "notifications/resources/list_changed" or (
                _ResourceListChangedNotification is not None
                and isinstance(root, _ResourceListChangedNotification)
            )
            if is_resources_changed:
                self._resources_stale = True
                task = asyncio.create_task(
                    self.refresh_resources(),
                    name=f"mcp-refresh-resources:{server_name}",
                )
                refresh_tasks.add(task)
                task.add_done_callback(refresh_tasks.discard)
                return

            is_res_updated = method == "notifications/resources/updated"
            is_task_status = method == "notifications/tasks/status"
            params_obj = getattr(root, "params", None)
            if not is_res_updated:
                try:
                    from mcp.types import ResourceUpdatedNotification
                    is_res_updated = isinstance(root, ResourceUpdatedNotification)
                except ImportError:
                    is_res_updated = False
            if is_res_updated and self._resource_updated_callbacks:
                uri = str(getattr(params_obj, "uri", "") or "")
                task = asyncio.create_task(
                    self._dispatch_callbacks(self._resource_updated_callbacks, uri, "resource_updated"),
                    name=f"mcp-resource-updated:{server_name}",
                )
                refresh_tasks.add(task)
                task.add_done_callback(refresh_tasks.discard)
                return

            if not is_task_status:
                try:
                    from mcp.types import TaskStatusNotification
                    is_task_status = isinstance(root, TaskStatusNotification)
                except ImportError:
                    is_task_status = False
            if is_task_status and self._task_status_callbacks:
                dump = getattr(params_obj, "model_dump", None)
                payload = dump(mode="json", exclude_none=True) if callable(dump) else dict(params_obj or {})
                task = asyncio.create_task(
                    self._dispatch_callbacks(self._task_status_callbacks, payload, "task_status"),
                    name=f"mcp-task-status:{server_name}",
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
            # ``start`` limits the first connection; nobody waits for a later one.
            async with asyncio.timeout(self.config.timeout_seconds if self._session_generation else None):
                initialized = await session.initialize()
                tools = await _every_page(session.list_tools, "tools")
            self.instructions = str(getattr(initialized, "instructions", None) or "").strip()
            self.serves_tasks = _serves_task_calls(getattr(initialized, "capabilities", None))
            self._protocol_version = getattr(initialized, "protocolVersion", None)
            ended = getattr(session, "ended", None) or asyncio.Event()
            self._session_ended = ended
            self._connected_at = time.monotonic()
            self._session = session
            self._session_generation += 1
            session_gen = self._session_generation
            self.tools = tools
            self.resources = []
            self._resources_stale = True
            self._prompts_stale = True
            self.touch()
            # Once we've reached this point at least once, clear any
            # leftover transient-error message so a successful
            # reconnection stops surfacing the prior failure to the UI.
            self.error = None
            self.error_kind = None
            self._last_error = None
            self.error_detail = None
            if self._auth_storage_key:
                _reauth_needed.pop(self._auth_storage_key, None)
            self._reauth_known = False
            if self.config.auth_kind == AUTH_OAUTH:
                await asyncio.to_thread(_clear_persisted_reauth, self.config.name)
            self._end_known.clear()
            if self._tools_changed_callbacks:
                await self._dispatch_callbacks(
                    self._tools_changed_callbacks,
                    list(self.tools),
                    "tools_changed",
                )
            self._ready.set()
            self._announce()
            # Hold the session open until either shutdown
            # (stop / worker exit) or a reconnect signal (call_tool
            # caught a session-expired error and wants the supervisor
            # to drop + rebuild). Either way, returning here exits the
            # ``async with`` and closes the underlying session.
            async def _session_unknown() -> bool:
                """Whether the server says that it does not know this session: it was
                started again, and no answer to a running call can come. The SDK
                does not tell when the stream of such a call breaks off. A server
                that answers late is busy with the call."""
                try:
                    await asyncio.wait_for(session.send_ping(), timeout=10.0)
                except Exception as exc:
                    return _failure_kind(exc) == _REFUSED
                return False

            async def _ping_watchdog() -> None:
                interval_s = min(_PING_SECONDS, max(10.0, float(self.config.timeout_seconds)))
                consecutive_fails = 0
                while not self._shutdown.is_set() and not self._reconnect_signal.is_set():
                    await asyncio.sleep(interval_s)
                    if self._shutdown.is_set() or self._reconnect_signal.is_set():
                        return
                    if not hasattr(session, "send_ping"):
                        continue
                    if self._inflight_calls > 0:
                        consecutive_fails = 0
                        if self.config.is_remote and await _session_unknown():
                            self._signal_reconnect(expected_generation=session_gen)
                            return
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
            ended_task = asyncio.create_task(ended.wait())
            ping_task = asyncio.create_task(_ping_watchdog(), name=f"mcp-ping:{server_name}")
            try:
                await asyncio.wait(
                    {shutdown_task, reconnect_task, ended_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                dropped = ended_task.done() and not (self._shutdown.is_set() or self._reconnect_signal.is_set())
            finally:
                # Whoever waits for an answer of this session stops waiting.
                ended.set()
                all_tasks = (shutdown_task, reconnect_task, ended_task, ping_task, *list(refresh_tasks))
                for t in all_tasks:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*all_tasks, return_exceptions=True)
            if dropped:
                # The server ended or hung up. The supervisor connects again
                # now, not when the next call or a ping finds out.
                raise ConnectionError("the server closed the connection")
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

            from .oauth_flow import LocalhostCallback, _make_redirect_handler, unattended
            from .token_storage import (
                FileTokenStorage,
                PersistentOAuthProvider,
                SignInEnded,
                SignInNeeded,
                sign_in_identity,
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
            # A client ID can be the https address of a client's metadata document.
            client_id = (str(oauth_cfg.client_id or "").strip() or None) if oauth_cfg else None

            storage = FileTokenStorage(self.config.name)
            _install_quiet_sign_in_filter(SignInNeeded)
            storage_key = str(storage.path())
            self._auth_storage_key = storage_key
            if unattended.get():
                # Nobody finishes a sign-in now: the one from before it is used.
                await asyncio.to_thread(storage.put_back)
            await asyncio.to_thread(storage.keep_only_for, *sign_in_identity(self.config))
            token_fp = await asyncio.to_thread(_token_fingerprint, storage)
            self._auth_token_fp = token_fp
            self._reauth_known = False
            if unattended.get():
                persisted_reason = (
                    await asyncio.to_thread(storage.reauth_needed, token_fp)
                    if token_fp is not None
                    else None
                )
                if token_fp is not None and (
                    _reauth_needed.get(storage_key) == token_fp
                    or persisted_reason is not None
                ):
                    _reauth_needed[storage_key] = token_fp
                    self._reauth_known = True
                    raise SignInNeeded(persisted_reason or SignInNeeded.shown_reason)
            else:
                _reauth_needed.pop(storage_key, None)
                await asyncio.to_thread(storage.clear_reauth_needed)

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
            host = oauth_cfg.redirect_host if oauth_cfg else "127.0.0.1"
            redirect_uri = f"http://{host}:{port}/callback"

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
            if client_id:
                from mcp.shared.auth import OAuthClientInformationFull
                is_cimd = str(client_id).startswith("https://")
                secret = None if is_cimd or oauth_cfg is None else oauth_cfg.client_secret
                known = await storage.get_client_info()
                # Also when the user entered another secret or port.
                if known is None or (known.client_secret, [str(uri) for uri in known.redirect_uris or ()]) != (
                        secret, [redirect_uri]):
                    await storage.set_client_info(
                        OAuthClientInformationFull(
                            client_id=client_id,
                            client_secret=secret,
                            token_endpoint_auth_method="client_secret_post" if secret else "none",
                            redirect_uris=[redirect_uri],
                        )
                    )

            sign_in_seconds = max(_SIGN_IN_SECONDS, self.config.timeout_seconds * 2 + 60)
            open_page = _make_redirect_handler(port)

            # The SDK invokes these hooks in order. Keep the listener, page
            # and answer in one cancellation scope, even for an instant redirect.
            sign_in_page: str

            async def _redirect_handler(url: str) -> None:
                nonlocal sign_in_page
                if unattended.get() or not self._starting:
                    # A tool call, a reconnect or OpenProgram's own start: nobody waits for a page.
                    raise SignInNeeded(SignInNeeded.shown_reason)
                sign_in_page = authorization_address(url)

            async def _callback_handler() -> tuple[str, Optional[str]]:
                cb = LocalhostCallback(port=port, timeout=sign_in_seconds)
                cb.expected_state = parse_qs(urlsplit(sign_in_page).query).get("state", [None])[0]
                self._sign_in_over = asyncio.Event()
                try:
                    await cb.start()
                    if not self._starting or self._shutdown.is_set():
                        raise SignInNeeded(SignInNeeded.shown_reason)
                    self._sign_in_answer = cb
                    await open_page(sign_in_page)
                    self.sign_in_url = sign_in_page.strip()
                    self._announce()
                    return await cb.wait()
                except (OSError, RuntimeError) as exc:
                    # Refused, or not finished in time. Not a connection failure:
                    # a retry would open the browser again by itself.
                    raise SignInEnded(exc) from exc
                finally:
                    self.sign_in_url = self._sign_in_answer = None
                    if self._sign_in_over is not None:
                        self._sign_in_over.set()
                    await cb.close()

            provider = PersistentOAuthProvider(
                server_url=self.config.url,
                client_metadata=client_metadata,
                storage=storage,
                redirect_handler=_redirect_handler,
                callback_handler=_callback_handler,
                timeout=sign_in_seconds,
                send_elsewhere=self._send_sign_in_request,
                sign_in_first=bool(client_id),
            )
            return headers, provider

        return headers, None

    async def _send_sign_in_request(self, request: httpx.Request) -> httpx.Response:
        """One request of the sign-in to an authorization server of another origin.

        The transport reaches the MCP server's origin alone. Another host has
        to be a public one with HTTPS: the server names it, not the owner.
        """
        from openprogram.host.security.url_policy import OwnerURLException, normalize_origin

        url, timeout = str(request.url), self.config.timeout_seconds
        if request.url.host == httpx.URL(self.config.url).host:
            transport = "sse" if self.config.type == "sse" else "http"
            consumer = f"mcp.configured.{transport}"
            exception = OwnerURLException(consumer=consumer, origin=normalize_origin(url))
            client = safe_http.configured_safe_async_client(consumer, url, owner_exception=exception, timeout=timeout)
        else:
            client = safe_http.safe_async_client("mcp.oauth.sign_in", timeout=timeout)
        async with client:
            return await client.request(request.method, url, headers=request.headers, content=request.content)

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


class MeshRemoteMCPTransport:
    """Zero-secret remote MCP client forwarding tool calls through an injected mesh RPC caller."""

    def __init__(
        self,
        *,
        peer_node_id: str,
        server_id: str,
        rpc_caller: Callable[..., Any],
        tools_snapshot: list[dict[str, Any]] | None = None,
    ) -> None:
        self.peer_node_id = str(peer_node_id or "").strip()
        self.server_id = str(server_id or "").strip()
        if not self.peer_node_id or not self.server_id:
            raise ValueError("peer_node_id and server_id are required")
        self._rpc_caller = rpc_caller
        self._tools = list(tools_snapshot or ())

    def list_tools(self) -> list[dict[str, Any]]:
        return [dict(t) for t in self._tools]

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout_s: float = 20.0,
    ) -> Any:
        res = self._rpc_caller(
            peer_node_id=self.peer_node_id,
            server_id=self.server_id,
            tool_name=str(tool_name or "").strip(),
            arguments=dict(arguments or {}),
            timeout_s=timeout_s,
        )
        if asyncio.iscoroutine(res) or hasattr(res, "__await__"):
            return await res
        return res

    async def close(self) -> None:
        return None
