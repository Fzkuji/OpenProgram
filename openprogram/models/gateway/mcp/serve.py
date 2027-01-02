"""OpenProgram's own MCP servers, which the gateway serves to agents.

After yetone/magpie ``internal/gateway/search_mcp.go`` (``serveMCP``,
``mcpServes``, ``mcpMessage``, ``mcpVersion``, ``toolResult``,
``readMCPBody``, ``OwnMCPServers``), ``internal/gateway/mcp_ask.go``
(``mcpExchange``, ``askClient``, ``clientAnswered``),
``internal/gateway/mcp_calls.go`` (``mcpUse``, ``callMCPTool``,
``mcpFailure``) and ``internal/gateway/mcp_key.go`` (``mcpKeyServe``,
``mcpKeyCall``, ``mcpKeyList``) (MIT License, Copyright (c) yetone).

Each server is MCP over streamable HTTP at ``/gateway/mcp/openprogram/<name>``
(:data:`PATH`): two segments under ``/gateway/mcp/``, so it never hides a
server OpenProgram is signed in to (``mcp_forward.py``, one segment). An
agent POSTs JSON-RPC messages, one or a batch, and each request is answered
with JSON; a single request by a client that takes an event stream back
may be answered with one instead, when the server asks the client
something first (:func:`ask_client`). A notification, or the client's
answer to the server, is answered 202. There is no stream of the server's
own (GET) and no session to end (DELETE). A client that initializes is
given an ``Mcp-Session-Id``: nothing is kept by it, but two clients of one
server are told apart by it (:attr:`Call.session`), as the browser server
gives each its own tab.

A server is a :class:`Server` (its name, what refusals call it, the
longest body it takes, and ``handle``), registered with :func:`register`;
a server not registered yet is looked for in the module
``openprogram.models.gateway.mcp_<name>`` (``-`` as ``_``), which registers
it when imported. ``handle(call)`` answers one request (``call.method``,
``call.params``): ``(result, None)``, or ``(None, error)`` for a JSON-RPC
error (:func:`rpc_error`). A tool's own failure is a result too:
``tool_result(text, True)``. Helpers answer the common requests
(:func:`initialize`, ``ping``).

The gateway's routes are let in by the owner-auth middleware (the gateway
key, an agent's own key or the owner token) and never with an ``Origin``:
an agent sends none, a web page does (``owner_auth.GATEWAY_MCP_PATH``).
OpenProgram's gateway keys aren't held to some MCP servers or tools, as a
magpie key can be (``access.Key.MCP``): every key may use every server and
tool (:func:`key_allows`, which ``tools/list`` and ``tools/call`` ask).

Each ``tools/call`` is a row of :func:`calls` and of the log, apart from the
model requests (magpie's ``usage.SourceMCP`` rows): which agent called which
tool of which server, when, the provider and model it used
(:meth:`Use.used`), how long it took and what a failure said. Its
arguments are never kept. The model requests a tool makes are labelled
``mcp`` in the usage ledger (``usage_scope``).
"""
from __future__ import annotations

import asyncio
import collections
import contextvars
import importlib
import inspect
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Union
from urllib.parse import urlsplit

_log = logging.getLogger(__name__)

#: Where OpenProgram's own MCP servers are served, by name.
PATH = "/gateway/mcp/openprogram/"
#: The MCP versions the servers speak, newest first: a client asking for
#: one of them is answered in it, any other in the first (magpie
#: ``searchMCPVersions``).
VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
#: The longest body a server takes unless it says otherwise.
DEFAULT_LIMIT = 1 << 20
#: How many tool calls :func:`calls` keeps.
KEPT_CALLS = 500
#: How much of a failure's message a row keeps (magpie ``keepMsg``).
_KEPT_MESSAGE = 300

Result = tuple[Any, Optional[dict[str, Any]]]
Handler = Callable[["Call"], Union[Result, Awaitable[Result]]]


@dataclass
class Server:
    """One of OpenProgram's own MCP servers: ``name`` is its path segment
    and its name in the call log, ``what`` names it in a refusal, ``limit``
    is the longest body it takes, ``handle`` answers each request. ``get``,
    when given, answers a GET of a path under the server's (``get(request,
    sub)``, the image server's kept files); a GET of the server itself is
    refused all the same."""

    name: str
    what: str
    handle: Handler
    limit: int = DEFAULT_LIMIT
    get: Optional[Callable[[Any, str], Any]] = None


_servers: dict[str, Server] = {}


def register(server: Server) -> Server:
    """Serve ``server`` at ``PATH + server.name``."""
    _servers[server.name] = server
    return server


def find(name: str) -> Optional[Server]:
    """The server called ``name``: one registered, else the one its module
    ``mcp_<name>`` registers when imported; ``None`` for none."""
    if name in _servers:
        return _servers[name]
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,40}", name or ""):
        return None
    target = f"{__package__}.{name.replace('-', '_')}"
    try:
        importlib.import_module(target)
    except ModuleNotFoundError as exc:
        if exc.name != target:
            raise
        return None
    return _servers.get(name)


def address(base: str, name: str) -> str:
    """The address of the server called ``name`` on the gateway at ``base``
    (its origin, ``http://127.0.0.1:<port>``, or a path under it)."""
    return base.rstrip("/") + PATH + name


# Messages

def rpc_error(code: int, message: str) -> dict[str, Any]:
    return {"code": code, "message": message}


def invalid(message: str) -> Result:
    """A request whose params can't be taken (-32602)."""
    return None, rpc_error(-32602, message)


def not_found(method: str) -> Result:
    return None, rpc_error(-32601, "method not found: " + method)


def tool_result(text: str, is_error: bool = False) -> dict[str, Any]:
    """A tool's answer of one text block (magpie ``toolResult``)."""
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def version(params: Any) -> str:
    """The MCP version an initialize is answered in (magpie ``mcpVersion``)."""
    asked = params.get("protocolVersion") if isinstance(params, dict) else None
    return asked if asked in VERSIONS else VERSIONS[0]


def server_version() -> str:
    try:
        from importlib.metadata import version as installed
        return installed("openprogram")
    except Exception:  # noqa: BLE001 - not installed as a package
        return "dev"


def initialize(call: "Call", name: str, title: str, instructions: str,
               capabilities: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """The answer to ``initialize``: tools, unless ``capabilities`` says more."""
    return {
        "protocolVersion": version(call.params),
        "capabilities": capabilities if capabilities is not None else {"tools": {}},
        "serverInfo": {"name": name, "title": title, "version": server_version()},
        "instructions": instructions,
    }


class ToolFailed(Exception):
    """What a tool says when it can't do what it was asked: answered as a
    result with ``isError`` (magpie ``searchMCPError``)."""


def failure_of(result: Any, error: Optional[dict[str, Any]]) -> str:
    """What a failed call said: its JSON-RPC error's message, or the text of
    a result that is an error; ``""`` for one that worked (magpie
    ``mcpFailure``)."""
    if error is not None:
        return str(error.get("message") or "failed")
    if not isinstance(result, dict) or not result.get("isError"):
        return ""
    for block in result.get("content") or []:
        if isinstance(block, dict) and block.get("type") == "text" and str(block.get("text") or "").strip():
            return str(block["text"])
    return "failed"


# One request

class Use:
    """What one tool call was (magpie ``mcpUse``): its server, the agent it
    was for, the tool that ran, and the provider and model of the last model
    request it made."""

    def __init__(self, server: str, agent: str) -> None:
        self.server = server
        self.agent = agent
        self.tool = ""
        self.provider = ""
        self.model = ""

    def used(self, provider: str, model: str) -> None:
        """The call's request went to ``provider``'s ``model``."""
        if provider:
            self.provider, self.model = provider, model

    def used_ref(self, ref: str) -> None:
        """:meth:`used` with ``provider/model``."""
        provider, sep, model = (ref or "").partition("/")
        if sep:
            self.used(provider, model)

    def on(self, server: str) -> None:
        """The call went to ``server`` (the hub's, whose tools are other servers')."""
        if server:
            self.server = server

    def as_agent(self, agent: str) -> None:
        if agent:
            self.agent = agent

    def named(self, tool: str) -> None:
        """The tool that ran, when the call named another (the hub's ``call_tool``)."""
        if tool:
            self.tool = tool


_use: contextvars.ContextVar[Optional[Use]] = contextvars.ContextVar("gateway_mcp_use", default=None)


def current_use() -> Optional[Use]:
    """The tool call running in this context, or ``None``."""
    return _use.get()


@dataclass
class Call:
    """One JSON-RPC request to a server: the HTTP request it came in, its
    ``method`` and ``params``, ``sub`` (the rest of the path after the
    server's name, ``""`` for none), the calling ``agent``, whether the
    caller is on this computer (``local``) and the client's ``session``."""

    request: Any
    method: str
    params: Any
    id: Any
    sub: str = ""
    agent: str = ""
    local: bool = False
    session: str = ""
    exchange: Optional["_Exchange"] = None
    use: Optional[Use] = None
    bus_token: str = ""
    caller_session_id: str = ""

    def __post_init__(self) -> None:
        hdrs = getattr(self.request, "headers", None) if self.request is not None else None
        if hdrs is not None:
            if not self.bus_token:
                self.bus_token = str(hdrs.get("x-openprogram-bus-token") or "").strip()
            if not self.caller_session_id:
                self.caller_session_id = str(hdrs.get("x-openprogram-session-id") or "").strip()
        elif self.request is None:
            if not self.bus_token:
                self.bus_token = str(os.environ.get("OPENPROGRAM_BUS_TOKEN") or "").strip()
            if not self.caller_session_id:
                self.caller_session_id = str(os.environ.get("OPENPROGRAM_SESSION_ID") or "").strip()

    @property
    def headers(self) -> Any:
        return self.request.headers

    @property
    def arguments(self) -> dict[str, Any]:
        """A ``tools/call``'s arguments: ``{}`` when it gave none."""
        args = self.params.get("arguments") if isinstance(self.params, dict) else None
        return args if isinstance(args, dict) else {}

    @property
    def tool(self) -> str:
        """The tool a ``tools/call`` names."""
        name = self.params.get("name") if isinstance(self.params, dict) else None
        return name if isinstance(name, str) else ""


# Asking the client (magpie mcp_ask.go)

_END = object()


class _Exchange:
    """One POST's answer: ``can_stream`` when the client takes an event
    stream back for it, ``streamed`` once the stream has begun."""

    def __init__(self, can_stream: bool) -> None:
        self.can_stream = can_stream
        self.streamed = asyncio.Event()
        self.events: asyncio.Queue = asyncio.Queue()

    def send(self, message: Any) -> None:
        self.events.put_nowait(message)
        self.streamed.set()


#: The requests made of clients, by id, each waiting for its answer.
_asked: dict[str, asyncio.Future] = {}


class CantAsk(Exception):
    """The client takes no event stream back, so nothing can be asked of it."""


async def ask_client(call: Call, method: str, params: Any = None, wait: float = 30.0) -> dict[str, Any]:
    """Makes a request of the client ``call`` came from and is its answer
    (its ``result`` or ``error``), given within ``wait`` seconds (magpie
    ``askClient``): the POST is answered with an event stream, the request
    one event on it, the client POSTs its answer, and the reply ends it."""
    exchange = call.exchange
    if exchange is None or not exchange.can_stream:
        raise CantAsk("the client takes no event stream back")
    ident = "openprogram-" + secrets.token_urlsafe(12)
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    _asked[ident] = future
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": ident, "method": method}
    if params is not None:
        message["params"] = params
    try:
        exchange.send(message)
        try:
            return await asyncio.wait_for(future, wait)
        except asyncio.TimeoutError:
            raise TimeoutError(f"the client didn't answer {method} in {wait:g} s") from None
    finally:
        _asked.pop(ident, None)


def _answered(message: dict[str, Any]) -> None:
    """Hands a client's answer to the request it is of; one of nothing
    asked is let be."""
    ident = message.get("id")
    future = _asked.pop(ident if isinstance(ident, str) else json.dumps(ident), None)
    if future is not None and not future.done():
        future.set_result({k: message[k] for k in ("result", "error") if k in message})


# The call log (magpie mcp_calls.go)

_calls: collections.deque = collections.deque(maxlen=KEPT_CALLS)


def calls() -> list[dict[str, Any]]:
    """The tool calls answered, oldest first: ``time``, ``agent``,
    ``server``, ``tool``, ``provider``, ``model``, ``ms``, ``error``."""
    return list(_calls)


def note_call(*, agent: str, server: str, tool: str, provider: str = "", model: str = "",
              started: float, millis: int, error: str = "", endpoint: str = "") -> None:
    """Writes one tool call's row; ``endpoint`` is the server's path,
    ``"stdio"`` for one an agent runs itself (magpie ``logMCPCall``)."""
    row = {"time": started, "agent": agent, "server": server, "tool": tool[:_KEPT_MESSAGE],
           "provider": provider if model else "", "model": model, "ms": max(millis, 0),
           "error": error[:_KEPT_MESSAGE], "endpoint": endpoint}
    _calls.append(row)
    _log.info("MCP %s %s.%s by %s%s in %d ms%s", endpoint or "-", server, row["tool"], agent or "-",
              f" on {provider}/{model}" if model else "", row["ms"], f": {row['error']}" if row["error"] else "")


async def _call_tool(server: Server, call: Call) -> Result:
    """Answers a ``tools/call``, a row of the call log (magpie ``callMCPTool``)."""
    from openprogram.models.usage.context import usage_scope
    use = Use(server.name, call.agent)
    call.use = use
    token = _use.set(use)
    started = time.time()
    try:
        with usage_scope(call_kind="mcp", call_label=f"{call.agent or 'mcp'}:{server.name}/{call.tool}"):
            result, error = await _handle(server, call)
    finally:
        _use.reset(token)
    note_call(agent=use.agent, server=use.server, tool=use.tool or call.tool, provider=use.provider,
              model=use.model, started=started, millis=int((time.time() - started) * 1000),
              error=failure_of(result, error), endpoint=PATH + server.name + (f"/{call.sub}" if call.sub else ""))
    return result, error


async def _handle(server: Server, call: Call) -> Result:
    try:
        answer = server.handle(call)
        if inspect.isawaitable(answer):
            answer = await answer
    except ToolFailed as failed:
        return tool_result(str(failed), True), None
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a server's fault is the request's error
        _log.exception("MCP server %s: %s failed", server.name, call.method)
        return None, rpc_error(-32603, f"{server.what} failed: {exc}")
    return answer


# Gateway keys (magpie mcp_key.go)

def key_allows(request: Any, server: str, tool: str = "") -> bool:
    """Whether the request's gateway key may use ``server`` (and its
    ``tool``): OpenProgram's keys aren't held to some MCP servers, so every
    key may use every one."""
    del request, server, tool
    return True


# Serving

def local(request: Any) -> bool:
    """A request from this computer: a loopback peer, nothing forwarded
    (magpie ``local``). Only such a caller's file paths name files here."""
    from openprogram.host.security.backend_endpoint import is_loopback_host
    client = getattr(request, "client", None)
    host = getattr(client, "host", None) if client is not None else None
    if not host or not is_loopback_host(str(host)):
        return False
    headers = request.headers
    return not any(headers.get(name) for name in
                   ("forwarded", "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip"))


def _plain(status: int, message: str, headers: Optional[dict[str, str]] = None):
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(message + "\n", status_code=status, headers=headers)


def _agent_of(request: Any) -> str:
    try:
        from ..attribution import agent_of
        return agent_of(request, "mcp")
    except Exception:  # noqa: BLE001 - an agent that can't be named is "mcp"
        return "mcp"


async def dispatch(request: Any, rest: str):
    """``/gateway/mcp/openprogram/<server>[/<sub>]``: the server named,
    answering the request; 404 for none."""
    name, _, sub = (rest or "").strip("/").partition("/")
    server = find(name)
    if server is None:
        known = ", ".join(sorted(_servers)) or "none"
        return _plain(404, f"OpenProgram serves no MCP server called {name!r} (it serves {known})")
    if request.method == "GET" and sub and server.get is not None:
        answer = server.get(request, sub)
        return await answer if inspect.isawaitable(answer) else answer
    return await serve(request, server, sub)


async def serve(request: Any, server: Server, sub: str = ""):
    """Answers the JSON-RPC messages POSTed to ``server`` (magpie ``serveMCP``)."""
    from fastapi.responses import JSONResponse, StreamingResponse

    if request.headers.get("origin"):
        return _plain(403, f"{server.what} MCP server answers agents, not web pages")
    if not key_allows(request, server.name):
        return _plain(403, f"the gateway key may not use the MCP server {server.name}")
    if request.method != "POST":
        return _plain(405, "POST JSON-RPC messages here (MCP Streamable HTTP)", {"Allow": "POST"})
    length = request.headers.get("content-length") or ""
    if length.isdigit() and int(length) > server.limit:
        return _plain(413, "the request body is longer than this server takes", {"Connection": "close"})
    body = (await request.body()).strip()
    if len(body) > server.limit:
        return _plain(413, "the request body is longer than this server takes", {"Connection": "close"})
    try:
        parsed = json.loads(body) if body else None
    except ValueError:
        parsed = None
    batch = isinstance(parsed, list)
    messages = parsed if batch else [parsed]
    if not messages or not all(isinstance(m, dict) for m in messages):
        return JSONResponse({"jsonrpc": "2.0", "id": None,
                             "error": rpc_error(-32700, "parse error: the body isn't a JSON-RPC message")},
                            status_code=400)
    headers: dict[str, str] = {}
    session = request.headers.get("mcp-session-id") or ""
    if not session and any(m.get("method") == "initialize" for m in messages):
        session = headers["Mcp-Session-Id"] = secrets.token_hex(16)
    exchange = _Exchange(not batch and "text/event-stream" in (request.headers.get("accept") or ""))
    agent = _agent_of(request)
    here = local(request)
    bus_token = str(request.headers.get("x-openprogram-bus-token") or "").strip()
    caller_sid = str(request.headers.get("x-openprogram-session-id") or "").strip()

    async def answer_all() -> list[dict[str, Any]]:
        out = []
        for message in messages:
            method = message.get("method")
            ident = message.get("id")
            # a notification (no id), or the client's answer to a request of
            # the server's, which goes to the request it answers
            if not method and ident is not None:
                _answered(message)
            if ident is None or not isinstance(method, str) or not method:
                continue
            call = Call(request=request, method=method, params=message.get("params") or {}, id=ident, sub=sub,
                        agent=agent, local=here, session=session, exchange=exchange,
                        bus_token=bus_token, caller_session_id=caller_sid)
            if method == "tools/call":
                if not key_allows(request, server.name, call.tool):
                    result, error = None, rpc_error(-32602, f"the gateway key may not use the tool {call.tool} "
                                                            f"of the MCP server {server.name}")
                else:
                    result, error = await _call_tool(server, call)
            else:
                result, error = await _handle(server, call)
            reply: dict[str, Any] = {"jsonrpc": "2.0", "id": ident}
            if error is not None:
                reply["error"] = error
            else:
                reply["result"] = result
            out.append(reply)
        return out

    task = asyncio.ensure_future(answer_all())
    if exchange.can_stream:
        began = asyncio.ensure_future(exchange.streamed.wait())
        await asyncio.wait({task, began}, return_when=asyncio.FIRST_COMPLETED)
        began.cancel()
        if exchange.streamed.is_set():
            def ended(done: asyncio.Future) -> None:
                if not done.cancelled() and done.exception() is None and done.result():
                    exchange.events.put_nowait(done.result()[0])
                elif not done.cancelled() and done.exception() is not None:
                    exchange.events.put_nowait({"jsonrpc": "2.0", "id": messages[0].get("id"),
                                                "error": rpc_error(-32603, str(done.exception()))})
                exchange.events.put_nowait(_END)
            task.add_done_callback(ended)

            async def events():
                try:
                    while True:
                        event = await exchange.events.get()
                        if event is _END:
                            return
                        yield f"event: message\ndata: {json.dumps(event, ensure_ascii=False)}\n\n".encode("utf-8")
                finally:
                    if not task.done():
                        task.cancel()

            return StreamingResponse(events(), media_type="text/event-stream",
                                     headers={**headers, "Cache-Control": "no-cache"})
    out = await task
    if not out:
        from fastapi.responses import Response
        return Response(status_code=202, headers=headers)
    return JSONResponse(out if batch else out[0], headers=headers)


__all__ = [
    "Call", "CantAsk", "DEFAULT_LIMIT", "PATH", "Server", "ToolFailed", "Use", "VERSIONS", "address",
    "ask_client", "calls", "current_use", "dispatch", "failure_of", "find", "initialize", "invalid",
    "key_allows", "local", "not_found", "note_call", "register", "rpc_error", "serve", "server_version",
    "stdio_main", "tool_result", "version",
]


def _stdio_forward_headers(auth_key: str, mcp_session_id: str = "") -> dict[str, str]:
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "openprogram-mcp-stdio/1",
        "Authorization": f"Bearer {auth_key}",
    }
    if mcp_session_id:
        headers["Mcp-Session-Id"] = mcp_session_id
    bus_token = (os.environ.get("OPENPROGRAM_BUS_TOKEN") or "").strip()
    if bus_token:
        headers["X-OpenProgram-Bus-Token"] = bus_token
    session_id = (os.environ.get("OPENPROGRAM_SESSION_ID") or "").strip()
    if session_id:
        headers["X-OpenProgram-Session-Id"] = session_id
    return headers


def stdio_main(argv: Optional[list[str]] = None) -> int:
    """Stdio JSON-RPC bridge to ``/gateway/mcp/openprogram/<server>`` on local loopback."""
    from ..agents import local_api

    args = list(sys.argv[1:] if argv is None else argv)
    server_name = (args[0] if args else "sessions").strip() or "sessions"
    base = (os.environ.get("OPENPROGRAM_URL") or "").strip()
    if not base:
        from ..address import worker_base_url
        base = worker_base_url()
    url = address(base, server_name)
    parsed = urlsplit(url)
    if parsed.scheme != "http" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        sys.stderr.write(f"Refused non-loopback OpenProgram MCP URL: {url}\n")
        return 2
    auth_key = (os.environ.get("OPENPROGRAM_MCP_KEY") or "").strip()
    if not auth_key:
        from ..keys import gateway_key
        auth_key = gateway_key()

    out_lock = threading.Lock()

    def forward_line(raw_line: bytes) -> None:
        try:
            msg = json.loads(raw_line)
        except ValueError:
            return
        try:
            reply_obj = local_api.request(
                "POST",
                url,
                msg,
                headers=_stdio_forward_headers(auth_key),
                timeout=1830.0,
            )
            payload = b"" if reply_obj is None else json.dumps(reply_obj, ensure_ascii=False).encode("utf-8")
        except (local_api.NotRunning, local_api.ApiError) as exc:
            if not isinstance(msg, dict) or msg.get("id") is None:
                return
            payload = json.dumps({
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": rpc_error(-32603, f"OpenProgram Worker did not answer ({url}): {exc}"),
            }).encode("utf-8")
        if payload.strip():
            with out_lock:
                sys.stdout.buffer.write(payload.strip().replace(b"\n", b" ") + b"\n")
                sys.stdout.buffer.flush()

    first = True
    for line in sys.stdin.buffer:
        if not line.strip():
            continue
        if first:
            forward_line(line)
            first = False
        else:
            threading.Thread(target=forward_line, args=(line,), daemon=True).start()
    return 0


if __name__ == "__main__":
    raise SystemExit(stdio_main())
