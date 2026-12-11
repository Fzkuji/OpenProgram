"""The MCP hub: one MCP server an agent is given for all of OpenProgram's.

After yetone/magpie ``internal/gateway/hub_mcp.go`` (``hubMCP``,
``hubMCPCall``, ``hubNamed``, ``hubTools``, ``hubToolNamed``, ``hubCall``,
``hubMCPRun``, ``hubAbout``, ``hubDetails``, ``hubServerLine``,
``hubToolClause``, ``HubLine``, ``hubClause``, ``hubCut``, ``hubWait``,
``hubLate``, ``hubSecs``, ``routerVia``, ``routerLoop``, ``hubLoopCall``,
``hubWhere``, ``hubClient``, ``hubSession``) and
``internal/library/mcp_hub.go`` (``HubLink``, ``isMemory``,
``wantsCaller``) (MIT License, Copyright (c) yetone).

Served at ``/gateway/mcp/openprogram/hub/<agent>`` for an agent, and at
``/gateway/mcp/openprogram/hub`` for any other app (``mcp_serve.py``). Its
tools are those of the MCP servers OpenProgram's MCP page has turned on and
is connected to (``mcp_port.hub_servers``) and those of OpenProgram Memory
(``mcp_memory.py``), which magpie gives every agent; each is named
``<server>__<tool>`` and each call is handed on to the server it is of
(``mcp_port.call_tool``; memory's with the agent's folders and name in its
``_meta``, as magpie's library sends its own memory server them). A server
OpenProgram serves itself at ``/gateway/mcp/openprogram/…`` is never one of
the hub's: the hub would reach itself. Another computer's hub, given a
server for a remote OpenProgram provider (``extensions/mcp/remote_hub.py``),
is, but for another router. Another router that carries
``X-OpenProgram-Router`` naming this one has come round and is given
nothing. A call that doesn't answer within its server's call timeout (50
seconds for one with none) is an error naming the server, never a wait past
the agent's own. Tools only: no resources or prompts.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import socket
from typing import Any, Optional
from urllib.parse import quote

from . import memory as mcp_memory, port as mcp_port, serve as mcp_serve

NAME = "hub"
#: The name the hub's one entry goes by in an agent's MCP servers (magpie ``HubEntry``).
ENTRY = "openprogram"
#: Between a server's name and its tool's in the hub's names (magpie ``hubSep``).
SEP = "__"
#: Marks a request of another OpenProgram's router: the routers it came
#: through, comma-separated (magpie ``RouterHeader``).
ROUTER_HEADER = "X-OpenProgram-Router"
#: The most routers a request may have come through (magpie ``hubHopsMax``).
HOPS_MAX = 8
#: How long a call of a server with no call timeout of its own waits (magpie ``hubCallWait``).
CALL_WAIT = 50.0
#: How much of the instructions' first line every agent shows, and how long
#: the instructions are at most (magpie ``hubLineMax``, ``hubSayMax``).
LINE_MAX = 250
SAY_MAX = 2000
#: OpenProgram Memory's name among the hub's servers.
MEMORY = mcp_memory.SERVER_NAME
_UNSAFE = re.compile(r"[^A-Za-z0-9_-]")
_HUB_PATH = mcp_serve.PATH


def path(agent: str = "") -> str:
    """The hub's path on the gateway, for ``agent`` (``""``: any other app's)."""
    return _HUB_PATH + NAME + (("/" + quote(agent, safe="")) if agent else "")


def link(app: str, base: str) -> str:
    """The link that adds the hub to ``app`` at the gateway at ``base``,
    through the install link its vendor documents (magpie ``HubLink``):
    Cursor's ``cursor://anysphere.cursor-deeplink/mcp/install`` and VS
    Code's ``vscode:mcp/install``. Each app asks its user before it adds it."""
    url = base.rstrip("/") + path()
    if app == "cursor":
        config = json.dumps({"url": url}, separators=(",", ":"))
        return ("cursor://anysphere.cursor-deeplink/mcp/install?name=" + ENTRY + "&config="
                + base64.b64encode(config.encode()).decode())
    if app == "vscode":
        config = json.dumps({"name": ENTRY, "type": "http", "url": url}, separators=(",", ":"))
        return "vscode:mcp/install?" + quote(config, safe="")
    raise ValueError(f"OpenProgram has no install link for {app!r}")


def self_id() -> str:
    """This OpenProgram as a router names itself in ``X-OpenProgram-Router``."""
    from openprogram.state.paths import get_state_dir
    seed = f"{socket.gethostname()}|{get_state_dir()}"
    return hashlib.sha256(seed.encode("utf-8", "replace")).hexdigest()[:16]


def router_via(headers: Any) -> list[str]:
    return [v.strip() for v in str(headers.get(ROUTER_HEADER) or "").split(",") if v.strip()]


def router_loop(via: list[str]) -> bool:
    """A request that came round: through this router, or past ``HOPS_MAX``."""
    return len(via) > HOPS_MAX or self_id() in via


LOOP_SAY = ("This is OpenProgram's own MCP hub, reached through itself: a server in OpenProgram's MCP page points "
            "back at the hub (an address under " + _HUB_PATH + NAME + "), directly or through another OpenProgram's. "
            "It gives nothing to itself, so the loop ends here; remove that server in OpenProgram's MCP page.")
OFF_SAY = ("OpenProgram's MCP client isn't running, so the hub has only OpenProgram Memory's tools: the servers "
           "in OpenProgram's MCP page are given once it runs")


# The servers behind the hub

def _own_address(url: str) -> bool:
    """A server at one of OpenProgram's own MCP addresses: the hub would reach itself."""
    return _HUB_PATH in (url or "")


def servers(from_router: bool = False) -> list[dict[str, Any]]:
    """The servers behind the hub, by name: those of the MCP page the client
    is connected to, then OpenProgram Memory. A server at another computer's
    hub, made for a remote OpenProgram provider (``remote_openprogram.hub_of``),
    is one of them, but not for another OpenProgram's router, which isn't
    given a remote's back (magpie ``FromRouter``)."""
    from .. import remote_openprogram
    out = []
    try:
        found = mcp_port.hub_servers()
    except Exception:  # noqa: BLE001 - a client that can't be read gives none
        found = []
    for server in sorted(found, key=lambda s: str(s.get("name") or "")):
        url = str(server.get("url") or "")
        if not server.get("name") or server["name"] == MEMORY:
            continue
        if _own_address(url):
            if from_router or not remote_openprogram.hub_of(url):
                continue
        out.append(server)
    out.append({"name": MEMORY, "url": "", "title": mcp_memory.TITLE,
                "about": "memory shared by every agent: the user's preferences, rules and what each project needs",
                "timeout": 0.0, "tools": mcp_memory.tools(), "memory": True})
    return out


def cut_name(name: str, most: int) -> str:
    return name[:most]


def named(srv: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each tool named ``<server>__<tool>`` in the characters MCP clients take
    and 64 of them at most, a name two would share told apart by a number
    (magpie ``hubNamed``)."""
    out, seen = [], set()
    for server in srv:
        for spec in server.get("tools") or []:
            tool = str(spec.get("name") or "")
            if not tool:
                continue
            base = _UNSAFE.sub("-", server["name"]) + SEP + _UNSAFE.sub("-", tool)
            name = cut_name(base, 64)
            n = 2
            while name in seen:
                suffix = f"_{n}"
                name = cut_name(base, 64 - len(suffix)) + suffix
                n += 1
            seen.add(name)
            out.append({"name": name, "server": server["name"], "tool": tool, "spec": spec,
                        "wait": float(server.get("timeout") or 0), "memory": bool(server.get("memory"))})
    return out


def spec_of(t: dict[str, Any], where: str) -> dict[str, Any]:
    """The tool as the agent is given it: the server's spec with the hub's
    name, its description starting ``[where]`` when the hub has a name."""
    spec = dict(t["spec"])
    spec["name"] = t["name"]
    if where:
        spec["description"] = f"[{where}] " + str(spec.get("description") or "")
    return spec


def tool_named(ts: list[dict[str, Any]], srv: list[dict[str, Any]], name: str) -> Optional[dict[str, Any]]:
    """The tool a call names: one listed, else a tool of a server behind the
    hub that its name starts with, which the server itself is asked for
    (magpie ``hubToolNamed``): a server's list can change after the agent
    read it. Two servers of one name in the hub's characters: none."""
    for t in ts:
        if t["name"] == name:
            return t
    found = []
    for server in srv:
        prefix = _UNSAFE.sub("-", server["name"]) + SEP
        if name.startswith(prefix) and len(name) > len(prefix):
            found.append({"name": name, "server": server["name"], "tool": name[len(prefix):], "spec": {},
                          "wait": float(server.get("timeout") or 0), "memory": bool(server.get("memory"))})
    return found[0] if len(found) == 1 else None


# What the hub says of itself (magpie hubAbout and its parts)

def _one_line(text: str) -> str:
    return " ".join(str(text or "").split())


def clause(text: str) -> str:
    """The first part of a description: up to its first comma, colon,
    semicolon or full stop outside brackets (magpie ``hubClause``)."""
    text = _one_line(text)
    depth = 0
    for i, c in enumerate(text):
        if c in "([":
            depth += 1
        elif c in ")]" and depth > 0:
            depth -= 1
        elif depth == 0 and i > 0 and (c in ",:;" or c == "." and text[i:].startswith(". ")):
            return text[:i].rstrip(".")
    return text.rstrip(".")


def cut(text: str, most: int) -> str:
    """``text`` in at most ``most`` characters, cut at a word with an ellipsis (magpie ``hubCut``)."""
    if len(text) <= most:
        return text
    c = text[:most - 1]
    if " " in c:
        c = c[:c.rindex(" ")]
    return c.rstrip(" ,") + "…"


def tool_clause(description: str) -> str:
    text = _one_line(description)
    if text.startswith("[") and "] " in text:
        text = text[text.index("] ") + 2:]
    return cut(clause(text), 80)


def line(srv: list[dict[str, Any]]) -> str:
    """One line naming the servers behind the hub, each with what it is for
    cut to fit ``LINE_MAX`` (magpie ``HubLine``)."""
    if not srv:
        return ""
    head, room = "Tools of ", LINE_MAX - 1
    short = [clause(_one_line(s.get("about") or "")) for s in srv]

    def said(abouts: list[str], kept: int) -> str:
        parts = [s["name"] + (f" ({abouts[i]})" if abouts[i] else "") for i, s in enumerate(srv[:kept])]
        if len(srv) - kept > 0:
            parts.append(f"and {len(srv) - kept} more")
        return head + ", ".join(parts)

    none = [""] * len(srv)
    kept = len(srv)
    while kept > 0 and len(said(none, kept)) > room:
        kept -= 1
    abouts = [""] * len(srv)
    left = room - len(said(none, kept))
    order = sorted((i for i in range(kept) if short[i]), key=lambda i: len(short[i]))
    for j, i in enumerate(order):
        share = left // (len(order) - j) - len(" ()")
        if share < 12:
            continue
        abouts[i] = cut(short[i], share)
        left -= len(abouts[i]) + len(" ()")
    return said(abouts, kept) + "."


def server_line(s: dict[str, Any], room: int) -> str:
    """A server's line in at most ``room`` characters (magpie ``hubServerLine``)."""
    head = "- " + s["name"]
    title = _one_line(s.get("title") or "")
    if title and title.lower() != s["name"].lower():
        head += f" ({title})"
    about = _one_line(s.get("about") or "").rstrip(".")
    tools = [t for t in (s.get("tools") or []) if t.get("name")]
    if not about and not tools or len(head) + 3 > room:
        return ""

    def say(about: str, names: list[str], more: int) -> str:
        parts = [about] if about else []
        if not names and more:
            parts.append(f"{more} tools")
        elif more:
            parts.append("Tools: " + ", ".join(names) + f", and {more} more")
        elif names:
            parts.append("Tools: " + ", ".join(names))
        return head + ": " + ". ".join(parts) + "."

    names = [str(t["name"]) for t in tools]
    described = [n + (f" ({tool_clause(t.get('description') or '')})" if tool_clause(t.get("description") or "")
                      else "") for n, t in zip(names, tools)]
    for listed in (described, names):
        if len(said := say(about, listed, 0)) <= room:
            return said
    if about:
        n = room // 2 - len(head) - 3
        about = "" if n < 12 else cut(about, n).rstrip("…")
    for kept in range(len(names), -1, -1):
        if len(said := say(about, names[:kept], len(names) - kept)) <= room:
            return said
    return cut(say(about, [], 0), room) if about else ""


def details(srv: list[dict[str, Any]], most: int) -> str:
    """A line for each server, within ``most`` characters in all, the room a
    short line leaves going to the others (magpie ``hubDetails``)."""
    full = [server_line(s, 1 << 20) for s in srv]
    order = sorted((i for i, f in enumerate(full) if f), key=lambda i: len(full[i]))
    lines = [""] * len(srv)
    left = most
    for j, i in enumerate(order):
        share = left // (len(order) - j) - 1
        said = server_line(srv[i], share)
        if said:
            lines[i] = said
            left -= len(said) + 1
    return "".join(f"{x}\n" for x in lines if x)


def about(srv: list[dict[str, Any]], here: str, tail: str) -> str:
    """The instructions: the line, where the hub is, a line for each server,
    then ``tail``, within ``SAY_MAX`` (magpie ``hubAbout``)."""
    if not srv:
        return tail + (" " + here if here else "")
    out = line(srv) + "\n" + (here + "\n" if here else "")
    return out + details(srv, SAY_MAX - len(out) - len(tail)) + tail


def where(call: mcp_serve.Call) -> str:
    """What the hub says of itself: this computer's name to an agent on
    another computer, nothing to one on this computer (magpie ``hubWhere``)."""
    return "" if call.local else socket.gethostname()


def client_of(headers: Any) -> str:
    """The product a request's User-Agent starts with (magpie ``hubClient``)."""
    return str(headers.get("user-agent") or "").strip().split(" ", 1)[0]


def secs(wait: float) -> str:
    return f"{wait:g}s"


def late(wait: float) -> str:
    """Why a call ended unanswered (magpie ``hubLate``)."""
    if wait > 0:
        return f"it didn't answer in {secs(wait)}, the call timeout it has in OpenProgram's MCP page"
    return (f"it didn't answer in {secs(CALL_WAIT)}; a longer call timeout can be given to it in OpenProgram's "
            "MCP page")


# Answering

async def _run(call: mcp_serve.Call, t: dict[str, Any], args: dict[str, Any]) -> Any:
    """Runs one tool on its server (magpie ``hubCall``, ``hubMCPRun``): an error
    result naming the server when it is down or doesn't answer in time."""
    use = call.use or mcp_serve.current_use()
    if use is not None:
        use.on(t["server"])
        use.as_agent(call.sub or call.agent)
        use.named(t["name"])
    wait = t["wait"] if t["wait"] > 0 else CALL_WAIT
    try:
        if t["memory"]:
            meta = dict(call.params.get("_meta") or {}) if isinstance(call.params.get("_meta"), dict) else {}
            meta[mcp_memory.ROOTS_META] = await mcp_memory.roots_of(call, meta)
            meta[mcp_memory.CLIENT_META] = client_of(call.headers)
            inner = mcp_serve.Call(request=call.request, method="tools/call",
                                   params={"name": t["tool"], "arguments": args, "_meta": meta}, id=call.id,
                                   agent=call.agent, local=call.local, session=call.session,
                                   exchange=call.exchange, use=use)
            try:
                result, error = await asyncio.wait_for(mcp_memory.handle(inner), wait)
            except mcp_serve.ToolFailed as failed:
                return mcp_serve.tool_result(str(failed), True)
            if error is not None:
                return mcp_serve.tool_result(f"The MCP server {t['server']} couldn't run {t['tool']}: "
                                             f"{error.get('message')}", True)
            return result
        return await asyncio.wait_for(mcp_port.call_tool(t["server"], t["tool"], args), wait)
    except asyncio.TimeoutError:
        return mcp_serve.tool_result(f"The MCP server {t['server']} couldn't run {t['tool']}: {late(t['wait'])}",
                                     True)
    except Exception as exc:  # noqa: BLE001 - said to the agent, naming the server
        return mcp_serve.tool_result(f"The MCP server {t['server']} couldn't run {t['tool']}: {exc}", True)


def _loop_answer(call: mcp_serve.Call) -> mcp_serve.Result:
    """A request of the hub to itself (magpie ``hubLoopCall``)."""
    if call.method == "initialize":
        return mcp_serve.initialize(call, ENTRY, "OpenProgram MCP hub", LOOP_SAY), None
    if call.method == "ping":
        return {}, None
    if call.method == "tools/list":
        return {"tools": []}, None
    if call.method == "tools/call":
        return mcp_serve.tool_result(LOOP_SAY, True), None
    return mcp_serve.not_found(call.method)


async def handle(call: mcp_serve.Call) -> mcp_serve.Result:
    """One request (magpie ``hubMCPCall``); ``call.sub`` is the agent's id."""
    if call.headers.get(ROUTER_HEADER) and router_loop(router_via(call.headers)):
        return _loop_answer(call)
    agent = call.sub
    from_router = bool(call.headers.get(ROUTER_HEADER))
    if call.method == "initialize":
        mcp_memory.remember_client(call)
        say = ("The tools of the MCP servers OpenProgram's MCP page has turned on, and OpenProgram Memory's, each "
               "named <server>__<tool>. Add servers in OpenProgram's MCP page.")
        title, here = "OpenProgram MCP hub", ""
        if (w := where(call)):
            here = (f"This hub: {w}. Each of its tools' descriptions starts with [{w}]; when another MCP server gives "
                    "the same tools, choose between them by this.")
            title += " · " + w
        if not mcp_port.loaded():
            say = OFF_SAY + ". " + say
        return mcp_serve.initialize(call, ENTRY, title, about(servers(from_router), here, say),
                                    {"tools": {"listChanged": True}}), None
    if call.method == "ping":
        return {}, None
    if call.method == "tools/list":
        return {"tools": [spec_of(t, where(call)) for t in named(servers(from_router))]}, None
    if call.method != "tools/call":
        return mcp_serve.not_found(call.method)
    srv = servers(from_router)
    t = tool_named(named(srv), srv, call.tool)
    if t is None:
        if agent:
            return mcp_serve.invalid(f"unknown tool {call.tool}: no MCP server turned on for {agent} in OpenProgram "
                                     "gives it")
        return mcp_serve.invalid(f"unknown tool {call.tool}: no MCP server in OpenProgram gives it")
    return await _run(call, t, call.arguments), None


SERVER = mcp_serve.register(mcp_serve.Server(NAME, "OpenProgram's MCP hub", handle, limit=4 << 20))

__all__ = ["ENTRY", "NAME", "ROUTER_HEADER", "SERVER", "about", "clause", "cut", "handle", "line", "link", "named",
           "path", "router_loop", "servers", "tool_named"]
