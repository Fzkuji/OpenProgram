"""OpenProgram's MCP servers given to Claude Desktop on its gateway.

After yetone/magpie ``internal/library/desktop_managed.go`` (MIT License,
Copyright (c) yetone). Claude Desktop in its 3p mode runs only commands from
its ``claude_desktop_config.json``, and its Connectors' "Add custom
connector" needs a claude.ai sign-in it doesn't have there. What it takes in
3p mode is its gateway profile's ``managedMcpServers``, a list of servers it
connects to itself (Desktop's ``managedConfigSchemas``: flatKey
``managedMcpServers``, 3p scope from 1.2581.0)::

    Claude-3p/configLibrary/<OpenProgram's id>.json
      {"managedMcpServers":[{"name":"linear","transport":"http",
        "url":"https://mcp.linear.app/mcp","headers":{…}}, …]}

So each remote server set up in OpenProgram's MCP page (``mcp_servers.json``
in the state folder, ``extensions/mcp/config.py``, reached through
``mcp_port``), turned on, goes there as
``{name, transport, url, headers}``, on connect and on every sync; a server
by command stays OpenProgram's alone, as magpie gives Desktop none. The
gateway's own servers picked for Desktop (``own_mcp``: web search, image
recognition, images, the browser, OpenProgram's tools, memory and the
rest) go after them, at the gateway's
``/gateway/mcp/openprogram/<name>`` with Desktop's own key.

The list is the user's too: Desktop's own window adds to it, and a profile
the user made for this gateway starts OpenProgram's. OpenProgram writes and
takes out only the entries it wrote, by the names it keeps of them (the
stash record's ``mcp_managed``, magpie ``Applied.Managed``), in their place
in the list; an entry of the user's by a server's name is left as it is and
that server isn't given. Disconnecting takes OpenProgram's entries out of
the profile kept for the next connect, the user's staying.

Desktop drops an entry it can't read and, when it can read none of them,
blocks every tool, so only what it takes is written: a url of https, or of
http on its loopback names alone (127.0.0.1, localhost, [::1]). A server's
headers go as the user set them, a bearer token set as its sign-in as the
``Authorization`` header (magpie keeps it among the headers). A server over
streamable HTTP OpenProgram is signed in to with OAuth is given as the
gateway's ``http://127.0.0.1:<port>/gateway/mcp/<name>`` (magpie
``through``, ``mcp_forward.py``), which that rule takes and which adds
OpenProgram's token: its headers but ``Authorization`` go along, and
``Authorization`` is Desktop's own gateway key, which lets it in. Its tokens
never leave OpenProgram; one OpenProgram isn't signed in to is given at its
own address, and Desktop signs in to it itself.
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Optional
from urllib.parse import urlparse

_log = logging.getLogger(__name__)

KEY = "managedMcpServers"
#: The agent whose profile this is, whose own gateway key a lent server's
#: entry carries.
AGENT = "claude_desktop"
#: The stash record's map of each set of Desktop's folders (``Paths.key``)
#: to the names of the entries OpenProgram wrote in its profile.
RECORD = "mcp_managed"
#: The fingerprint of the servers last given, which the keeper compares.
GIVEN = "mcp_given"


def url_ok(url: Any) -> bool:
    """A server url Desktop's managedMcpServers takes (magpie ``desktopURLOK``):
    https, or http to 127.0.0.1, localhost or [::1]."""
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url.strip())
        host = (parsed.hostname or "").lower()
    except ValueError:
        return False
    if not parsed.netloc:
        return False
    if parsed.scheme == "https":
        return True
    return parsed.scheme == "http" and host in ("127.0.0.1", "localhost", "::1")


def entry_for(cfg: Any, gateway: Optional[tuple[str, str]] = None) -> dict[str, Any]:
    """A remote server of OpenProgram's as an entry of managedMcpServers.
    ``gateway`` is the gateway's address and Desktop's key there: given, a
    server OpenProgram is signed in to goes as the gateway's address for it
    (magpie ``through``)."""
    from ..mcp import forward as mcp_forward, port as mcp_port
    headers = {str(k): str(v) for k, v in (cfg.headers or {}).items()}
    url = cfg.url.strip()
    if gateway is not None and mcp_forward.lends(cfg):
        # OpenProgram's token goes in place of an Authorization of the user's
        base, key = gateway
        url = mcp_forward.address(base, cfg.name)
        headers = {name: value for name, value in headers.items() if name.lower() != "authorization"}
        headers["Authorization"] = f"Bearer {key}"
    elif (bearer := mcp_port.bearer_token(cfg)) \
            and not any(name.lower() == "authorization" for name in headers):
        headers["Authorization"] = f"Bearer {bearer}"
    out: dict[str, Any] = {"name": cfg.name, "transport": cfg.type, "url": url}
    if headers:
        out["headers"] = headers
    return out


def _gateway() -> tuple[str, str]:
    """The gateway as Desktop's main process reaches it, on this computer
    (magpie ``gateway.URL()``), and Desktop's own key there."""
    from ..address import worker_base_url
    from . import find
    from .engine import agent_key
    return worker_base_url(stable=True), agent_key(find(AGENT))


def given() -> list[dict[str, Any]]:
    """The entries of the servers OpenProgram gives Desktop: each remote one
    turned on whose url Desktop takes, in the MCP page's order, one
    OpenProgram is signed in to at the gateway's address for it. One it
    doesn't take is logged and left out (magpie ``errDesktopURL``). After
    them, the gateway's own servers picked for Desktop (``own_mcp``), at the
    gateway's address with Desktop's own key."""
    try:
        from ..mcp import port as mcp_port
        configs = mcp_port.servers()
    except Exception:  # noqa: BLE001 - no MCP config readable: none given
        _log.debug("MCP servers not read for Claude Desktop", exc_info=True)
        configs = []
    from ..mcp import forward as mcp_forward
    out = []
    gateway: Optional[tuple[str, str]] = None
    for cfg in configs:
        if not cfg.is_remote or not cfg.name:
            continue
        if mcp_forward.lends(cfg):
            # Desktop's main process connects to the gateway itself, on this computer
            gateway = gateway or _gateway()
            out.append(entry_for(cfg, gateway))
            continue
        if not url_ok(cfg.url):
            _log.info("MCP server %s not given to Claude Desktop: it connects to a remote server only "
                      "over https, or over http on this computer", cfg.name)
            continue
        out.append(entry_for(cfg))
    return out + _own(out, gateway)


def _own(given_: list[dict[str, Any]], gateway: Optional[tuple[str, str]]) -> list[dict[str, Any]]:
    """The gateway's own MCP servers picked for Desktop, none by a name an
    MCP page server has."""
    from . import own_mcp
    try:
        if not own_mcp.picked(AGENT):
            return []
        base, key = gateway or _gateway()
        entries = own_mcp.managed_entries(AGENT, base, key)
    except Exception:  # noqa: BLE001 - the gateway's own servers not readable: none given
        _log.debug("OpenProgram's own MCP servers not given to Claude Desktop", exc_info=True)
        return []
    taken = {entry["name"] for entry in given_}
    return [entry for entry in entries if entry["name"] not in taken]


def fingerprint(entries: list[dict[str, Any]]) -> str:
    """What the keeper compares to tell the servers given changed."""
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode("utf-8")).hexdigest()


def listed(doc: dict[str, Any]) -> Optional[list[Any]]:
    """The profile's managedMcpServers as Desktop reads it (magpie
    ``desktopManagedList``): a list, or a JSON string holding one; ``[]``
    when the key is missing, ``None`` when it is neither."""
    value = doc.get(KEY)
    if value is None:
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return None
    return list(value) if isinstance(value, list) else None


def _name(entry: Any) -> str:
    return entry.get("name") or "" if isinstance(entry, dict) and isinstance(entry.get("name"), str) else ""


def _first(entries: list[Any], name: str) -> Optional[int]:
    return next((i for i, entry in enumerate(entries) if _name(entry) == name), None)


def _with_rest(entry: dict[str, Any], old: Optional[dict[str, Any]]) -> dict[str, Any]:
    """``entry`` with what else the one OpenProgram wrote has in it since
    (Desktop's toolPolicy, an icon) kept, those keys in name order (magpie
    ``desktopManagedEntry``)."""
    out = dict(entry)
    if isinstance(old, dict):
        for key in sorted(k for k in old if k not in ("name", "transport", "url", "headers")):
            out[key] = old[key]
    return out


def plan(entries: list[Any], ours: list[str], give: list[dict[str, Any]]) -> tuple[list[Any], list[str]]:
    """The list with OpenProgram's entries as they should be now, and the
    names of OpenProgram's in it (magpie ``syncDesktopManaged`` for one
    profile): an entry it wrote for a server no longer given goes, the
    others in place; a server given is written over its entry, or after
    the others; one the user has an entry of that name of their own is not
    given."""
    out = list(entries)
    names = {entry["name"] for entry in give}
    for name in ours:
        if name in names:
            continue
        at = _first(out, name)
        if at is not None:
            del out[at]
    mine: list[str] = []
    for entry in give:
        name = entry["name"]
        at = _first(out, name)
        if name not in ours and at is not None:
            _log.info("MCP server %s not given to Claude Desktop: it has a server by this name of its own, "
                      "which OpenProgram leaves as it is", name)
            continue
        new = _with_rest(entry, out[at] if at is not None else None)
        if at is not None:
            out[at] = new
        else:
            out.append(new)
        mine.append(name)
    return out, mine


def take_out(doc: dict[str, Any], ours: list[str]) -> None:
    """OpenProgram's entries out of a profile's list, the user's staying,
    the key going with the last of them (magpie ``desktopManagedDel``)."""
    entries = listed(doc)
    if not entries or not ours:
        return
    left = list(entries)
    for name in ours:
        at = _first(left, name)
        if at is not None:
            del left[at]
    if len(left) == len(entries):
        return
    if left:
        doc[KEY] = left
    else:
        doc.pop(KEY, None)
