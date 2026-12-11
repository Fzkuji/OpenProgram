"""The user's own browser, through OpenProgram, as an MCP server of the gateway's own.

After yetone/magpie ``internal/gateway/browser.go`` (``browserMCP``,
``browserMCPCall``, ``browserSession``), ``internal/gateway/browser_one.go``
(``browserActions``, ``browserOneTool``, ``browserUnfold``) and
``internal/gateway/browser_tools.go`` (``browserInstructions``) (MIT
License, Copyright (c) yetone).

The agents the gateway serves use the user's own browser, its tabs signed
in to whatever the user is: streamable HTTP at
``/gateway/mcp/openprogram/browser`` (``mcp_serve``), one tool, ``browser``,
whose ``action`` names what to do (magpie's actions and arguments). Each
call is carried out by OpenProgram's ``computer_use`` on a browser target
(``type="browser"``): the user's Chromium browsers through the Playwright
Extension, Safari and Firefox, ``app`` naming which (the first one ready, or
the one ``use_browser`` picked for the session); with none ready, the App's
own browser. Each client of the server (its ``Mcp-Session-Id``, else the
agent) is a session of its own, so it goes on in the tab it was working in.

The browser acts as the user wherever they are signed in, so it is used
only by agents on this computer: a request from another computer is
refused, as magpie hands no browser of this computer's to another one.
``dialog`` has no counterpart in ``computer_use`` and answers so; the
others map to its actions (``snapshot``/``text``/``screenshot`` to
``get_state``, ``console`` to ``read_console_messages``, ``record_start``/
``record_stop`` to its video recording), and ``screenshot: true`` on any
action adds a picture of the page after it.
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

from . import serve as mcp_serve
from .. import own_mcp_port
from .serve import Call, ToolFailed

NAME = "browser"
TOOL = "browser"

INSTRUCTIONS = """The browser tool uses the user's own browser (Chrome, Edge or another Chromium browser with the Playwright Extension, Safari or Firefox): its real tabs, signed in to the sites the user is signed in to. Use it when a task needs the user's sessions or a real browser.
How to work:
- Start with tab_new (with a url) or snapshot. You work in tabs of your own, so the user goes on using their browser undisturbed.
- snapshot shows the page as an accessibility tree. Elements you can act on carry a ref; pass it to click, type and the rest. Every action answers with the page after it, so you rarely need another snapshot.
- With more than one browser ready, calls go to the first: action browsers lists them, and use_browser picks one.
- When the layout or an image matters, add screenshot: true to an action, or take a screenshot.
- This is the user's browser: you can close only tabs you opened, don't change their settings, and ask before sending, buying, posting or deleting anything on their behalf. When a site wants a sign-in, a captcha or a 2FA code, ask the user to do it in the tab, then go on."""

#: magpie's actions, in its order, each as ``computer_use``'s action and the
#: arguments it stands for.
ACTIONS: dict[str, tuple[str, dict[str, Any]]] = {
    "tabs": ("list_tabs", {}),
    "tab_new": ("create_tab", {}),
    "tab_select": ("get_state", {}),
    "tab_close": ("close_tab", {}),
    "browsers": ("", {}),
    "use_browser": ("", {}),
    "navigate": ("navigate", {}),
    "back": ("back", {}),
    "forward": ("forward", {}),
    "reload": ("reload", {}),
    "snapshot": ("get_state", {}),
    "click": ("click", {}),
    "type": ("type_text", {}),
    "press": ("press_key", {}),
    "hover": ("hover", {}),
    "select": ("set_value", {}),
    "scroll": ("scroll", {}),
    "drag": ("drag", {}),
    "upload": ("upload_file", {}),
    "wait": ("wait", {}),
    "screenshot": ("get_state", {"include": "screenshot"}),
    "evaluate": ("evaluate", {}),
    "text": ("get_state", {}),
    "console": ("read_console_messages", {}),
    "dialog": ("", {}),
    "record_start": ("start_video_recording", {}),
    "record_stop": ("stop_video_recording", {}),
}
#: The tools of magpie's eighteen-tool list, still taken from a client that
#: listed them before (``browser_click`` is ``click``).
_OLD_NAMES = {"browser_" + action: action for action in
              ("navigate", "snapshot", "click", "type", "press", "hover", "select", "scroll", "drag", "upload",
               "wait", "screenshot", "evaluate", "text", "console", "dialog")}

#: The browser each session picked (``use_browser``).
_chosen: dict[str, str] = {}


def tool() -> dict[str, Any]:
    """The one tool, as tools/list gives it (magpie ``browserOneTool``)."""
    def text(said: str) -> dict[str, Any]:
        return {"type": "string", "description": said}

    def flag(said: str) -> dict[str, Any]:
        return {"type": "boolean", "description": said}

    def number(said: str) -> dict[str, Any]:
        return {"type": "number", "description": said}

    def texts(said: str) -> dict[str, Any]:
        return {"type": "array", "items": {"type": "string"}, "description": said}
    return {
        "name": TOOL,
        "title": "Browser",
        "description": (
            "Act in the user's own browser, in tabs of your own. Actions, with the arguments each takes:\n"
            "tabs: list them. tab_new [url, front]. tab_select [tab]. tab_close [tab]. browsers: the ones found. "
            "use_browser [browser].\n"
            "navigate [url]. back. forward. reload.\n"
            "snapshot: the page as an accessibility tree, a ref on each element you can act on.\n"
            "click [ref, double, button, modifiers]. type [ref, text, clear, submit]. press [key, ref]. hover [ref]. "
            "select [ref, values]. scroll [direction, amount, ref]. drag [from, to]. upload [ref, paths].\n"
            "wait [text, seconds]. screenshot. evaluate [script, ref]. text: the visible text. console [level, "
            "limit].\n"
            "record_start: record the page. record_stop: the recording, for the user to see what was done.\n"
            "Every action takes tab, and screenshot: true to add a picture of the page to its answer."),
        "inputSchema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": list(ACTIONS)},
            "tab": text("A tab, from tabs. Default: this session's own tab, else a new one."),
            "ref": text("An element's ref from the latest snapshot."),
            "url": text("navigate, tab_new: the address."),
            "text": text("type: what to type; wait: until the page shows this."),
            "front": flag("tab_new: show it to the user, only when they asked to see it."),
            "browser": text("use_browser: its name from browsers (chrome, edge, safari, firefox)."),
            "double": flag("click: double-click."),
            "button": {"type": "string", "enum": ["left", "right", "middle"]},
            "modifiers": {"type": "array", "items": {"type": "string", "enum": ["Alt", "Control", "Meta", "Shift"]}},
            "clear": flag("type: replace what the field holds (default true)."),
            "submit": flag("type: press Enter after."),
            "key": text("press: a key or chord (Enter, Control+a)."),
            "values": texts("select: the options, by value or label."),
            "direction": {"type": "string", "enum": ["down", "up", "left", "right"], "description": "scroll."},
            "amount": number("scroll: pixels."),
            "from": text("drag: the ref to drag."),
            "to": text("drag: the ref to drop on."),
            "paths": texts("upload: full paths of files on this computer."),
            "seconds": number("wait: just this long (at most 60)."),
            "script": text("evaluate: an expression, or a function (called with the ref's element)."),
            "level": {"type": "string", "enum": ["all", "errors", "network"]},
            "limit": number("console: the most recent messages."),
            "screenshot": flag("Add a picture of the page to the answer."),
        }, "required": ["action"]},
        "annotations": {"readOnlyHint": False, "openWorldHint": True},
    }


def unfold(arguments: dict[str, Any]) -> tuple[str, str, dict[str, Any], bool]:
    """A ``browser`` call as magpie's action, ``computer_use``'s action and
    its arguments, and whether a picture is wanted after it (magpie
    ``browserUnfold``). Raises :class:`ToolFailed` for an action not known."""
    name = str(arguments.get("action") or "")
    if name not in ACTIONS:
        raise ToolFailed("BAD_ARGS: action is one of " + ", ".join(ACTIONS))
    action, implied = ACTIONS[name]
    a = arguments
    args: dict[str, Any] = dict(implied)
    ref = str(a.get("ref") or "")
    if name == "tab_new":
        if a.get("url"):
            args["url"] = str(a["url"])
        if a.get("front") is not None:
            args["visible"] = bool(a["front"])
    elif name == "navigate":
        args["url"] = str(a.get("url") or "")
    elif name == "click":
        args["element"] = ref
        if a.get("double"):
            args["click_count"] = 2
        if a.get("button"):
            args["mouse_button"] = str(a["button"])
        if isinstance(a.get("modifiers"), list) and a["modifiers"]:
            args["modifiers"] = [str(m) for m in a["modifiers"]]
    elif name == "type":
        args.update(element=ref, text=str(a.get("text") or ""))
        for key in ("clear", "submit"):
            if a.get(key) is not None:
                args[key] = bool(a[key])
    elif name == "press":
        args["key"] = str(a.get("key") or "")
        if ref:
            args["element"] = ref
    elif name == "hover":
        args["element"] = ref
    elif name == "select":
        values = a.get("values") if isinstance(a.get("values"), list) else []
        args.update(element=ref, value=values[0] if len(values) == 1 else values)
    elif name == "scroll":
        if a.get("direction"):
            args["direction"] = str(a["direction"])
        if a.get("amount") is not None:
            args["pixels"] = a["amount"]
        if ref:
            args["element"] = ref
    elif name == "drag":
        args.update(element=str(a.get("from") or ""), to_element=str(a.get("to") or ""))
    elif name == "upload":
        paths = a.get("paths") if isinstance(a.get("paths"), list) else []
        args.update(element=ref, path=str(paths[0]) if paths else "")
    elif name == "wait":
        if a.get("text"):
            args["text"] = str(a["text"])
        if a.get("seconds") is not None:
            args["seconds"] = min(float(a["seconds"] or 0), 60.0)
    elif name == "evaluate":
        args["script"] = str(a.get("script") or "")
        if ref:
            args["element"] = ref
    elif name == "console":
        level = str(a.get("level") or "all")
        if level == "network":
            action = "read_network_requests"
        if level == "errors":
            args["only_errors"] = True
        if a.get("limit") is not None:
            args["limit"] = int(a["limit"])
    return name, action, args, bool(a.get("screenshot"))


def session_of(call: Call) -> str:
    """The session a call goes on in: its client's (magpie ``browserSession``)."""
    return f"gateway-mcp:{call.agent or 'mcp'}:{call.session or 'default'}"


def _ready() -> list[dict[str, Any]]:
    try:
        return [row for row in own_mcp_port.browsers() if row.get("ready")]
    except LookupError:
        return []


def browser_for(session: str) -> str:
    """The browser a session's calls go to: the one it picked, else the
    first ready; ``""`` (the App's own) for none."""
    ready = [str(row.get("name") or "") for row in _ready()]
    picked = _chosen.get(session, "")
    if picked and picked in ready:
        return picked
    return ready[0] if ready else ""


def _listed(session: str) -> str:
    rows = _ready()
    if not rows:
        return "No browser of the user's can be operated: install the Playwright Extension in Chrome or Edge. " \
               "Calls go to OpenProgram's own browser."
    using = browser_for(session)
    return "\n".join(f"{row['name']} ({row.get('label') or row['name']})" + (" ← calls go here" if row['name'] == using
                                                                             else "") for row in rows)


def _content(answer: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    if answer.get("text"):
        out.append({"type": "text", "text": str(answer["text"])})
    for mime, data in answer.get("images") or []:
        out.append({"type": "image", "data": data, "mimeType": mime})
    return out or [{"type": "text", "text": "(done)"}]


async def run(call: Call) -> dict[str, Any]:
    """One ``browser`` call carried out (magpie ``browserMCPCall``)."""
    if not call.local:
        raise ToolFailed("OpenProgram's browser answers agents on the computer it runs on, not another computer's")
    arguments = dict(call.arguments)
    if call.tool in _OLD_NAMES:
        arguments["action"] = _OLD_NAMES[call.tool]
    name, action, args, shot = unfold(arguments)
    session = session_of(call)
    if name == "browsers":
        return mcp_serve.tool_result(_listed(session))
    if name == "use_browser":
        wanted = str(arguments.get("browser") or "").strip().lower()
        ready = {str(row.get("name") or "").lower(): row for row in _ready()}
        found = ready.get(wanted) or next((row for row in ready.values()
                                           if str(row.get("label") or "").lower() == wanted), None)
        if found is None:
            raise ToolFailed(f"no browser {wanted!r} is ready: the browsers action lists them")
        _chosen[session] = str(found["name"])
        return mcp_serve.tool_result(f"Calls now go to {found['name']}. The tabs action lists its tabs.")
    if name == "dialog":
        raise ToolFailed("NOT_SUPPORTED: OpenProgram's browser answers a page's dialog itself; take a snapshot")
    if not own_mcp_port.has("browser"):
        raise ToolFailed("OpenProgram's browser isn't loaded in this process")
    target = {"type": "browser", "app": browser_for(session), "title": str(arguments.get("tab") or ""),
              "action": action, "args": args}
    answer = await asyncio.to_thread(own_mcp_port.browser, target, session)
    content = _content(answer)
    if shot and not answer.get("is_error") and action != "get_state":
        picture = await asyncio.to_thread(own_mcp_port.browser, {**target, "action": "get_state",
                                                                 "args": {"include": "screenshot"}}, session)
        content += [block for block in _content(picture) if block["type"] == "image"]
    return {"content": content, "isError": bool(answer.get("is_error"))}


async def handle(call: Call) -> tuple[Any, Optional[dict[str, Any]]]:
    if call.method == "initialize":
        return mcp_serve.initialize(call, "openprogram-browser", "OpenProgram Browser", INSTRUCTIONS), None
    if call.method == "ping":
        return {}, None
    if call.method == "tools/list":
        return {"tools": [tool()]}, None
    if call.method == "tools/call":
        if call.tool != TOOL and call.tool not in _OLD_NAMES:
            return mcp_serve.invalid(f"unknown tool {call.tool}")
        return await run(call), None
    return mcp_serve.not_found(call.method)


SERVER = mcp_serve.register(mcp_serve.Server(NAME, "OpenProgram's browser", handle, 1 << 20))

__all__ = ["ACTIONS", "INSTRUCTIONS", "NAME", "SERVER", "TOOL", "browser_for", "run", "session_of", "tool", "unfold"]
