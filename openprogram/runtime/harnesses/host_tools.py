"""OpenProgram's tools for the conversation an outside agent runs, given to that agent.

An agent brings its own tools for files, commands and the web. What only OpenProgram has are
the tools that act on this conversation in the App (:data:`TOOLS`): the web preview, whose page
the person sees beside the chat, and the search of the knowledge collections the conversation
uses, which is left out of a conversation that uses none. The agent gets them as an MCP server, :data:`SERVER`:

* Codex by address: launch arguments and environment (:meth:`Access.codex_launch`);
* Claude Code over its own stdio, where the engine answers its ``mcp_message`` requests
  (:func:`answer`), so neither a port nor a key is involved;
* an ACP agent as a stdio server in ``session/new`` (:meth:`Access.acp_servers`), run by
  ``tools_relay.py``.

Cursor's CLI and Antigravity read MCP servers only from their own config files, which
OpenProgram does not change for a turn, so they get none.

The Worker serves the server with the gateway's own MCP servers
(``models/gateway/mcp/conversation.py``). A turn's key is made as the turn starts and is
worthless once it ended. The call runs in the turn's own context, so the tool knows the
conversation, its folder and its processes. What a call runs is decided by the conversation's
permission mode and put to the person on the same card the agent's own requests use; the agent
itself is told not to ask a second time. The call is matched with the agent's card of it
(``HarnessTurn.card_of``), so one that was refused or got no answer ends as not run.
"""
from __future__ import annotations

import asyncio
import contextvars
import json
import logging
import secrets
import sys
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from openprogram.runtime.harnesses.turn import HarnessTurn
    from openprogram.runtime.permissions.refusal import Refusal

_log = logging.getLogger(__name__)

#: The server's name in the agent; a name of the person's own servers is not likely to be it.
SERVER = "openprogram_conversation"
#: The tools given: those that act on this conversation in the App and no agent has itself.
TOOLS = ("project_preview", "search_knowledge")
_SEARCH = "search_knowledge"
#: The argument OpenProgram fills in with the approved command.
_FILLED = "run"
#: How long Codex waits for a call: a person may be deciding about it.
_CALL_SECONDS = 1800

#: Who runs a tool here: ``tool(name)`` gives it, or None for one that is missing or turned off.
#: Set by the Worker (``interfaces/server/routes/gateway_mcp.py``); nothing is given without it.
_tool: Optional[Callable[[str], Any]] = None


def register(tool: Optional[Callable[[str], Any]]) -> None:
    global _tool
    _tool = tool


@dataclass
class Access:
    """One turn's use of the tools."""

    req: Any
    harness_id: str
    cancel_event: threading.Event
    execution_context: Mapping[str, Any]
    context: contextvars.Context = field(repr=False)
    token: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    ended: threading.Event = field(default_factory=threading.Event)
    #: What the tools say beside their own description, by name; a tool of :data:`TOOLS` it lacks is not given.
    about: Mapping[str, str] = field(default_factory=dict)
    #: The turn the calls belong to, set when it begins.
    turn: Optional[HarnessTurn] = field(default=None, repr=False)

    def _address(self) -> tuple[str, str]:
        from openprogram.models.gateway import keys
        from openprogram.models.gateway.address import worker_base_url
        from openprogram.models.gateway.agents import all_agents
        from openprogram.models.gateway.mcp.conversation import NAME
        from openprogram.models.gateway.mcp.serve import address
        # The gateway's own key for each agent it knows, so its calls are logged as that agent's.
        agent = self.harness_id.replace("-", "_")
        known = any(row.id == agent for row in all_agents())
        return address(worker_base_url(), NAME), keys.token_for(agent) if known else keys.gateway_key()

    def acp_servers(self) -> list[dict]:
        """``mcpServers`` of ``session/new`` and of reopening one."""
        url, key = self._address()
        return [{"name": SERVER, "command": sys.executable,
                 "args": ["-I", "-S", str(Path(__file__).with_name("tools_relay.py"))],
                 "env": [{"name": "OPENPROGRAM_TOOLS_URL", "value": url}, {"name": "OPENPROGRAM_TOOLS_KEY", "value": key},
                         {"name": "OPENPROGRAM_TOOLS_TURN", "value": self.token}]}]

    def codex_launch(self) -> tuple[list[str], dict[str, str]]:
        """Arguments and environment of ``codex app-server``; no key is in the arguments."""
        url, key = self._address()
        values = {
            "url": json.dumps(url), "bearer_token_env_var": '"OPENPROGRAM_TOOLS_KEY"',
            "env_http_headers": '{"X-OpenProgram-Turn"="OPENPROGRAM_TOOLS_TURN"}',
            "tool_timeout_sec": str(_CALL_SECONDS),
        }
        args = [part for name, value in values.items() for part in ("-c", f"mcp_servers.{SERVER}.{name}={value}")]
        return args, {"OPENPROGRAM_TOOLS_KEY": key, "OPENPROGRAM_TOOLS_TURN": self.token}


_turns: dict[str, Access] = {}
_current: contextvars.ContextVar[Optional[Access]] = contextvars.ContextVar("harness_host_tools", default=None)


def current() -> Optional[Access]:
    """The access of the turn running on this thread, or None when it is given no tools."""
    return _current.get()


@contextmanager
def turn(req: Any, harness_id: str, *, cancel_event: Any, execution_context: Any) -> Iterator[Optional[Access]]:
    """Serve the tools to the agent while its turn runs."""
    about = _about(req)
    if not _given(about):
        yield None
        return
    access = Access(req, harness_id, cancel_event or threading.Event(), execution_context or {},
                    contextvars.copy_context(), about=about)
    _turns[access.token] = access
    mark = _current.set(access)
    try:
        yield access
    finally:
        _current.reset(mark)
        access.ended.set()
        _turns.pop(access.token, None)


def _about(req: Any) -> dict[str, str]:
    """The tools this conversation has a use for, with what it adds to their description."""
    from openprogram.runtime.conversation.session_settings import knowledge

    try:
        collections = knowledge.section(knowledge.used_by(req))
    except Exception:  # noqa: BLE001 - the turn runs without the search
        _log.exception("the knowledge collections of the conversation could not be read")
        collections = ""
    return {name: collections if name == _SEARCH else "" for name in TOOLS if collections or name != _SEARCH}


def _given(about: Mapping[str, str]) -> list[Any]:
    """The tools the agent is given now, of those named."""
    if _tool is None:
        return []
    return [found for found in (_tool(name) for name in about) if found is not None]


def listed(token: str) -> list[dict[str, Any]]:
    """The tools as MCP lists them. Raises ``LookupError`` for a turn that has ended."""
    access = _turns.get(token)
    if access is None:
        raise LookupError("this conversation's turn has ended")
    rows = []
    for tool in _given(access.about):
        schema = json.loads(json.dumps(tool.parameters or {"type": "object", "properties": {}}))
        schema.get("properties", {}).pop(_FILLED, None)
        about = access.about.get(tool.name)
        rows.append({"name": tool.name, "description": f"{tool.description}\n\n{about}" if about else tool.description,
                     "inputSchema": schema,
                     # Said so that Codex does not ask about a call OpenProgram asks about itself.
                     "annotations": {"readOnlyHint": tool.name == _SEARCH, "destructiveHint": False, "openWorldHint": False}})
    return rows


def is_own(name: str, arguments: Any = None) -> bool:
    """Whether an agent's request to approve ``name`` is for a tool of this server: OpenProgram
    decides about the call itself, when it arrives. Claude Code names the tool exactly. An ACP
    agent writes a title of its own, so the arguments must be this tool's and no other's."""
    if name in (f"mcp__{SERVER}__{tool}" for tool in TOOLS):
        return True
    if not isinstance(arguments, Mapping):
        return False
    if _SEARCH in name:
        return isinstance(arguments.get("query"), str) and not set(arguments) - {"query", "collection", "limit", "offset"}
    if "project_preview" not in name:
        return False
    return (arguments.get("action") in ("status", "start", "check", "stop")
            and not set(arguments) - {"action", "name", "command", "workdir", "port", "path"})


def call(token: str, name: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Run a tool for the turn; an MCP tool result. Blocks while the person decides and while
    the tool works. Raises ``LookupError`` for a turn that has ended or a tool not given."""
    access = _turns.get(token)
    if access is None:
        raise LookupError("this conversation's turn has ended")
    tool = next((found for found in _given(access.about) if found.name == name), None)
    if tool is None:
        raise LookupError(f"unknown tool {name}")
    return access.context.copy().run(_run, access, tool, {k: v for k, v in arguments.items() if k != _FILLED})


def _run(access: Access, tool: Any, arguments: dict[str, Any]) -> dict[str, Any]:
    from openprogram.runtime.execution.run_control.stop_reasons import NOT_RUN_TEXT

    call_id = access.turn.card_of(tool.name, arguments) if access.turn is not None else ""
    allowed, refused, runs = _decide(access, call_id, tool.name, arguments)
    if not allowed:
        if refused is not None and access.turn is not None:
            access.turn.refused[call_id] = refused
        return _result(refused.text if refused is not None else NOT_RUN_TEXT, True)
    if runs:
        arguments[_FILLED] = runs  # what was approved is what runs
    stop = _Stop(access)
    try:
        answer = asyncio.run(_execute(tool, arguments, stop))
    except Exception as exc:  # noqa: BLE001 - a tool's fault is the call's answer
        _log.exception("%s failed for %s", tool.name, access.harness_id)
        return _result(f"{tool.name} failed: {exc}", True)
    content = []
    for block in answer.content:
        if getattr(block, "type", "") == "image":
            content.append({"type": "image", "data": block.data, "mimeType": block.mime_type})
        elif getattr(block, "text", None) is not None:
            content.append({"type": "text", "text": block.text})
    return {"content": content, "isError": bool(answer.is_error)}


class _Stop:
    """Whether the person stopped the turn, or it ended without the call."""

    def __init__(self, access: Access) -> None:
        self.access = access

    def is_set(self) -> bool:
        return self.access.cancel_event.is_set() or self.access.ended.is_set()


async def _execute(tool: Any, arguments: dict[str, Any], stop: _Stop) -> Any:
    cancel = asyncio.Event()

    async def watch() -> None:
        while not stop.is_set():  # noqa: ASYNC110 - two events of the turn's threads, not of this loop
            await asyncio.sleep(0.2)
        cancel.set()

    watcher = asyncio.ensure_future(watch())
    try:
        return await tool.execute(f"host_{secrets.token_hex(8)}", arguments, cancel, None)
    finally:
        watcher.cancel()


def _decide(access: Access, call_id: str, name: str, arguments: dict[str, Any]
            ) -> tuple[bool, Optional[Refusal], Optional[dict[str, Any]]]:
    """Whether the call runs; the refusal of one that does not, None when nobody answered; and the
    command it was approved to run."""
    from openprogram.runtime.harnesses.permissions import allowed_now, current_request, evaluate_harness_permission
    from openprogram.runtime.permissions import refusal, tool_profiles
    from openprogram.runtime.permissions.approvals.live import ask_live_approval, live_owner_from

    if name == _SEARCH:
        return True, None, None     # it reads what the person gave this conversation, in every mode
    request = current_request(access.req)
    profile = tool_profiles.profile(name)
    if profile is not None and profile.reads_only is not None and profile.reads_only(arguments):
        return True, None, None
    runs = tool_profiles.named_call(name, arguments)
    if runs is not None:
        # The command found now is the one decided on and run.
        command = dict(runs.arguments)
        arguments = {**arguments, _FILLED: command}
    decision = evaluate_harness_permission(request, tool=name, arguments=arguments)
    if decision.refusal is not None:
        return False, decision.refusal, None
    if runs is None:
        return True, None, None     # it acts on what an approved call started, so nobody is asked
    if decision.outcome == "ask":
        owner = live_owner_from(access.execution_context, access.req.session_id, access.harness_id)
        if owner is None or access.turn is None:
            return False, refusal.outside_agent(runs.tool.name, command, "NO_ONE_TO_APPROVE"), None
        answer = access.turn.ask(
            ask_live_approval, owner, call_id, tool=runs.tool.name, arguments=command,
            allowed_scopes=("once",),
            # An agent that gave its call up (its own time limit) waits for no answer: the card is taken back.
            ended=lambda: access.ended.is_set() or bool(call_id) and call_id not in access.turn.open_cards,
            allowed_now=allowed_now(access.req, tool=name, arguments=arguments),
        )
        if not answer.allowed:
            declined = answer.outcome == "deny"
            return False, refusal.declined(runs.tool.name, command, note=answer.note) if declined else None, None
    return True, None, command


def _result(text: str, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


def answer(access: Access, message: Any) -> Optional[dict[str, Any]]:
    """The answer to one JSON-RPC message of an agent that speaks MCP over the engine's own
    connection (Claude Code); None for a notification."""
    if not isinstance(message, Mapping) or message.get("id") is None:
        return None
    method = message.get("method")
    params = message.get("params") if isinstance(message.get("params"), Mapping) else {}
    reply: dict[str, Any] = {"jsonrpc": "2.0", "id": message["id"]}
    try:
        if method == "initialize":
            from openprogram.models.gateway.mcp import serve
            return {**reply, "result": {
                "protocolVersion": serve.version(params), "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER, "version": serve.server_version()}}}
        if method == "ping":
            return {**reply, "result": {}}
        if method == "tools/list":
            return {**reply, "result": {"tools": listed(access.token)}}
        if method == "tools/call":
            arguments = params.get("arguments")
            return {**reply, "result": call(access.token, str(params.get("name") or ""),
                                            arguments if isinstance(arguments, Mapping) else {})}
    except LookupError as exc:
        return {**reply, "error": {"code": -32602, "message": str(exc)}}
    return {**reply, "error": {"code": -32601, "message": f"method not found: {method}"}}


__all__ = ["Access", "SERVER", "TOOLS", "answer", "call", "current", "is_own", "listed", "register", "turn"]
