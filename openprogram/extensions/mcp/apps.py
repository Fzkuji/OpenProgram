"""MCP Apps: a tool's interactive HTML view, shown in the chat.

The open MCP Apps extension (``io.modelcontextprotocol/ui``, SEP-1865) lets a
tool name a ``ui://`` resource in ``_meta.ui.resourceUri``. The resource is a
whole HTML document (``text/html;profile=mcp-app``) the host renders in a
sandboxed iframe next to the call, hands the call's input and result, and lets
call back the tools of the same server.

The MCP client here does the server-facing half:

* it tells every server it can render such views (``initialize`` advertises
  :data:`EXTENSION_ID` with :data:`MIME_TYPE`, ``client.py``);
* while a tool that names a view runs, it reads the resource
  (``resources/read``, :func:`app_view`) and reports it with its declared
  content policy as the call's progress; the result's ``details["mcp_app"]``
  adds the raw call result (:func:`with_result`). The tool block carries it
  to the Web chat;
* it runs the calls a view makes back (:func:`call_from_app`): only tools of
  the view's own server that the server lets views call, decided by the same
  permission rules the conversation's model calls go through, and asked on
  the conversation's approval card when they would ask;
* it reads the view's own server's resources for it (:func:`read_for_app`)
  and keeps what the view tells the model for the next turn
  (:func:`update_model_context`).

Design: docs/reference/design/integrations/extensions/mcp-apps.html.
"""
from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from types import SimpleNamespace
from typing import Any, Mapping, Optional

_log = logging.getLogger(__name__)

#: The extension a client advertises under ``capabilities.extensions``.
EXTENSION_ID = "io.modelcontextprotocol/ui"
#: The resource type of a view.
MIME_TYPE = "text/html;profile=mcp-app"
#: What ``initialize`` sends for :data:`EXTENSION_ID`.
CLIENT_SETTINGS = {"mimeTypes": [MIME_TYPE]}

#: A view larger than this is not shown; the call's text result still is.
MAX_HTML_CHARS = 2 * 1024 * 1024
#: The raw result handed to a view; beyond this only its text blocks go.
MAX_RESULT_CHARS = 512 * 1024
_MAX_URI = 2048
_MAX_DOMAINS = 32

# A bare origin a view may name in its policy: scheme, host (optionally a
# leading ``*.`` wildcard label) and port. No path, query or quotes, so it
# cannot add a CSP keyword or a second directive.
_ORIGIN = re.compile(r"^(https|wss)://(\*\.)?[a-z0-9-]+(\.[a-z0-9-]+)*(:\d{1,5})?$")
_LOCAL_ORIGIN = re.compile(r"^(http|ws)://(localhost|127\.0\.0\.1|\[::1\])(:\d{1,5})?$")

#: The domain lists of a view's policy (resource ``_meta.ui.csp``), by the
#: name the block carries them under.
CSP_FIELDS = {
    "connect_domains": "connectDomains",
    "resource_domains": "resourceDomains",
    "frame_domains": "frameDomains",
    "base_uri_domains": "baseUriDomains",
}


def _meta_of(obj: Any) -> dict:
    meta = getattr(obj, "meta", None)
    return meta if isinstance(meta, dict) else {}


def resource_uri(tool: Any) -> Optional[str]:
    """The ``ui://`` view a tool names, or None.

    ``_meta.ui.resourceUri`` is the spec's key; the flat ``_meta["ui/resourceUri"]``
    is its deprecated form, which hosts still read (Codex, ZCode).
    """
    meta = _meta_of(tool)
    ui = meta.get("ui")
    uri = ui.get("resourceUri") if isinstance(ui, dict) else None
    if uri is None:
        uri = meta.get("ui/resourceUri")
    if not isinstance(uri, str) or not uri.startswith("ui://") or len(uri) > _MAX_URI:
        return None
    return uri


def visibility(tool: Any) -> tuple[str, ...]:
    """Who may call the tool: ``"model"``, ``"app"`` or both (the default)."""
    ui = _meta_of(tool).get("ui")
    declared = ui.get("visibility") if isinstance(ui, dict) else None
    if not isinstance(declared, list):
        return ("model", "app")
    return tuple(v for v in ("model", "app") if v in declared)


def normalize_origin(value: Any) -> Optional[str]:
    """``value`` as a bare origin a policy may list, or None."""
    if not isinstance(value, str):
        return None
    origin = value.strip().lower().rstrip("/")
    if _ORIGIN.match(origin) or _LOCAL_ORIGIN.match(origin):
        return origin
    return None


def normalize_csp(raw: Any) -> dict[str, list[str]]:
    """A view's declared ``csp`` with every entry checked; bad entries are dropped."""
    out: dict[str, list[str]] = {}
    if not isinstance(raw, dict):
        return out
    for field, wire in CSP_FIELDS.items():
        values = raw.get(wire)
        if not isinstance(values, list):
            continue
        kept: list[str] = []
        for value in values[:_MAX_DOMAINS]:
            origin = normalize_origin(value)
            if origin and origin not in kept:
                kept.append(origin)
        if kept:
            out[field] = kept
    return out


def content_security_policy(csp: Mapping[str, Any] | None) -> str:
    """The policy a view runs under: nothing beyond inline code, except the
    origins its resource declared.

    The spec's default block, without ``'self'``: the view's origin is opaque
    and ``'self'`` would name the App's own server, whose API a view must not
    reach. ``sandbox allow-scripts`` keeps the page sandboxed even if it is
    opened on its own.
    """
    checked = normalize_csp({CSP_FIELDS[k]: v for k, v in (csp or {}).items() if k in CSP_FIELDS})
    resource = checked.get("resource_domains", [])
    connect = checked.get("connect_domains", [])
    frame = checked.get("frame_domains", [])
    base = checked.get("base_uri_domains", [])

    inline = "'unsafe-inline'"
    none = "'none'"

    def directive(name: str, *sources: str) -> str:
        return " ".join((name, *(s for s in sources if s))) if any(sources) else f"{name} {none}"

    return "; ".join((
        "sandbox allow-scripts",
        f"default-src {none}",
        directive("script-src", inline, "blob:", "data:", *resource),
        directive("style-src", inline, *resource),
        directive("img-src", "data:", "blob:", *resource),
        directive("media-src", "data:", "blob:", *resource),
        directive("font-src", "data:", *resource),
        directive("connect-src", *connect),
        directive("frame-src", *frame),
        directive("base-uri", *base),
        "worker-src blob:",
        "object-src 'none'",
        "form-action 'none'",
        "frame-ancestors 'self'",
    ))


def _resource_html(contents: list[dict]) -> tuple[Optional[str], dict]:
    """The view's HTML and its ``_meta.ui`` from a ``resources/read`` result."""
    for item in contents:
        if not isinstance(item, dict):
            continue
        mime = str(item.get("mimeType") or "").split(";")[0].strip().lower()
        if mime != "text/html":
            continue
        meta = item.get("_meta") if isinstance(item.get("_meta"), dict) else item.get("meta")
        ui = meta.get("ui") if isinstance(meta, dict) and isinstance(meta.get("ui"), dict) else {}
        if isinstance(item.get("text"), str):
            return item["text"], ui
        blob = item.get("blob")
        if isinstance(blob, str):
            try:
                return base64.b64decode(blob, validate=True).decode("utf-8"), ui
            except (binascii.Error, UnicodeDecodeError):
                return None, {}
    return None, {}


def raw_result(result: Any) -> dict:
    """The call's MCP ``CallToolResult`` as the view receives it."""
    try:
        dumped = result.model_dump(mode="json", by_alias=True, exclude_none=True)
    except Exception:  # noqa: BLE001 — a result the SDK could not dump
        return {"content": [], "isError": True}
    if len(json.dumps(dumped, default=str)) <= MAX_RESULT_CHARS:
        return dumped
    texts = [b for b in dumped.get("content") or () if isinstance(b, dict) and b.get("type") == "text"]
    kept: list[dict] = []
    size = 0
    for block in texts:
        size += len(block.get("text") or "")
        if size > MAX_RESULT_CHARS:
            break
        kept.append(block)
    return {"content": kept, "isError": bool(dumped.get("isError"))}


async def app_view(client: Any, tool: Any) -> Optional[dict]:
    """The view ``tool`` names, read from its server, or None.

    None when the tool names no view, the server is gone, or the resource is
    not an HTML view or is too large: the call then reads as an ordinary one.
    The adapter reads it while the call runs, so the card shows the view with
    the call's input before its result lands.
    """
    uri = resource_uri(tool)
    if uri is None:
        return None
    try:
        contents = await client.read_resource(uri)
    except Exception as exc:  # noqa: BLE001 — the view is optional; the result stands
        _log.info("MCP App view %s of '%s' not read (%s)", uri, client.config.name, type(exc).__name__)
        return None
    html, ui = _resource_html(contents)
    if html is None or len(html) > MAX_HTML_CHARS:
        return None
    payload: dict[str, Any] = {
        "server": client.config.name,
        "tool": tool.name,
        "resource_uri": uri,
        "html": html,
    }
    csp = normalize_csp(ui.get("csp"))
    if csp:
        payload["csp"] = csp
    if isinstance(ui.get("prefersBorder"), bool):
        payload["prefers_border"] = ui["prefersBorder"]
    return payload


def with_result(view: dict, result: Any) -> dict:
    """``view`` once the call it belongs to has ``result``."""
    return {**view, "tool_result": raw_result(result)}


async def app_payload(client: Any, tool: Any, result: Any) -> Optional[dict]:
    """:func:`app_view` with the call's ``result``, or None."""
    view = await app_view(client, tool)
    return None if view is None else with_result(view, result)


def valid_payload(value: Any) -> Optional[dict]:
    """``value`` if it is a well-formed :func:`app_payload`, else None."""
    if not isinstance(value, dict):
        return None
    if not all(isinstance(value.get(k), str) and value[k] for k in ("server", "tool", "resource_uri", "html")):
        return None
    return value


# -- calls a view makes back -------------------------------------------------

class AppCallRefused(Exception):
    """A view asked for a call it may not make. ``code`` names why."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _request_for(session_id: str, authority: dict):
    """The conversation's current policy, as a turn of ``authority`` from the Web reads it."""
    from openprogram.runtime.permissions.rule import load_merged_rules
    from openprogram.runtime.permissions.state import permission_state
    from openprogram.state.authority import normalize_authority

    state = permission_state(session_id)
    return SimpleNamespace(
        session_id=session_id,
        source="web",
        agent_id="main",
        permission_mode=state["mode"],
        _permission_version=state["version"],
        permission_rules=load_merged_rules(session_id),
        **normalize_authority(authority),
    )


def _decide(namespaced: str, req, args: dict):
    from openprogram.runtime import program_host
    from openprogram.runtime.permissions.policy import permission_decision

    agent_tool = program_host.host().get(namespaced) or SimpleNamespace(name=namespaced)
    return permission_decision(agent_tool, req, args)


#: How long a view's call waits for its approval before it is refused.
APPROVAL_TIMEOUT_SECONDS = 300.0
_PRODUCER = "mcp_app"


def _ask_approval(session_id: str, server: str, namespaced: str, args: dict) -> str:
    """Ask the person about a view's call on the conversation's approval card.

    A turn asks at its Agent safe point; a view's call has no turn, so it
    opens an execution of its own in the conversation, leases one attempt and
    asks a live approval on it (``permissions.approvals.live``): the same
    ``question.asked`` card, answered through ``execution.wait.answer``. The
    execution ends with the answer. Returns ``allow``, ``deny`` or
    ``cancelled`` (timeout). "This conversation" and "always" are written as
    the same exact rules a turn's card writes.
    """
    from openprogram.runtime.events import emit_ws_frame
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.attempts import AttemptStore
    from openprogram.runtime.execution.model import ExecutionStatus
    from openprogram.runtime.permissions.approvals.approval import (
        _persist_always_allow_rule, _persist_session_allow_rule,
    )
    from openprogram.runtime.permissions.approvals.live import LiveOwner, ask_live_approval
    from openprogram.runtime.permissions.rule import exact_rule_for_call

    store = default_store()
    revision = store.create_revision(manifest={"entrypoint": "mcp_app_call", "tool": namespaced})
    execution = store.create_execution(session_id=session_id, revision_id=revision.revision_id)
    attempts = AttemptStore(store)
    leased, reserved = attempts.lease(execution.execution_id, expected_version=execution.status_version,
                                      owner_id=_PRODUCER)
    attempt, _running = attempts.activate(leased.attempt_id, generation=leased.generation,
                                          expected_execution_version=reserved.status_version)
    outcome = "cancelled"
    try:
        exact = exact_rule_for_call(namespaced, args) is not None
        decision = ask_live_approval(
            LiveOwner(session_id=session_id, execution_id=execution.execution_id,
                      attempt_id=attempt.attempt_id, generation=int(attempt.generation),
                      producer_id=f"{_PRODUCER}:{attempt.attempt_id}", store=store),
            tool=namespaced, arguments=args,
            prompt=f"允许执行 {namespaced}？",
            detail=json.dumps(args, ensure_ascii=False, indent=2, default=str)[:4000],
            reason=f"The {server} view in this conversation asks to run it.",
            allowed_scopes=("once", "session", "always") if exact else ("once",),
            publish=emit_ws_frame, timeout=APPROVAL_TIMEOUT_SECONDS,
        )
        outcome = decision.outcome
        if decision.allowed and decision.scope == "session":
            _persist_session_allow_rule(session_id, namespaced, args)
        elif decision.allowed and decision.scope == "always":
            _persist_always_allow_rule(session_id, namespaced, args)
    finally:
        current = store.get_execution(execution.execution_id)
        try:
            attempts.finish(attempt.attempt_id, generation=attempt.generation,
                            expected_execution_version=current.status_version,
                            target=ExecutionStatus.COMPLETED, outcome=outcome)
        except Exception:  # noqa: BLE001 - the answer stands; recovery settles the record
            _log.warning("approval execution %s not finished", execution.execution_id, exc_info=True)
    return outcome


def _app_tool(server: str, tool_name: str):
    from .registry import available, get_client

    client = get_client(server)
    if client is None or not available(client):
        raise AppCallRefused("server_unavailable", f"MCP server '{server}' is not connected")
    tool = next((t for t in client.tools if t.name == tool_name), None)
    if tool is None:
        raise AppCallRefused("tool_not_found", f"'{server}' has no tool '{tool_name}'")
    if "app" not in visibility(tool):
        raise AppCallRefused("tool_not_app_visible", f"'{tool_name}' is not callable from its view")
    return client


async def call_from_app(session_id: str, server: str, tool_name: str,
                        arguments: Any, *, authority: dict) -> dict:
    """Run the call a view of ``server`` made, returning the MCP result.

    The view names a tool of its own server only: ``tool_name`` is looked up
    on ``server`` and nowhere else. The server must let views call it
    (``_meta.ui.visibility`` includes ``"app"``), and the conversation's
    permission rules and mode decide it as they would a model call in a turn
    of ``authority``, the caller who shows the view. One they
    would ask about (Ask mode; Auto mode, whose reviewer judges a call against
    the turn that made it and has none here) waits for the person on the
    conversation's approval card (:func:`_ask_approval`).
    """
    import asyncio

    from .adapter import namespace_tool_name

    if not isinstance(arguments, dict):
        arguments = {}
    client = _app_tool(server, tool_name)
    namespaced = namespace_tool_name(server, tool_name)
    verdict = _decide(namespaced, _request_for(session_id, authority), arguments)
    if verdict.outcome == "deny":
        text = verdict.refusal.text if verdict.refusal is not None else f"{namespaced} is not allowed here"
        raise AppCallRefused("permission_denied", text)
    if verdict.outcome != "allow":
        answer = await asyncio.to_thread(_ask_approval, session_id, server, namespaced, arguments)
        if answer == "deny":
            raise AppCallRefused("user_declined", f"{namespaced} did not run: the person declined it.")
        if answer != "allow":
            raise AppCallRefused("approval_timeout", f"{namespaced} did not run: nobody answered its approval.")
    try:
        result = await client.call_tool(tool_name, arguments)
    except Exception as exc:  # noqa: BLE001 — the server's failure goes back to the view
        raise AppCallRefused("call_failed", f"{namespaced}: {exc}") from None
    return raw_result(result)


# -- resources a view reads --------------------------------------------------

#: The most a view receives from one ``resources/read``.
MAX_READ_CHARS = 2 * 1024 * 1024


async def read_for_app(server: str, uri: Any) -> dict:
    """``resources/read`` of ``uri`` on the view's own ``server``: the MCP result.

    The view names a URI only; the server is the one that sent the view, so
    it reads nothing another server holds.
    """
    from .registry import available, get_client

    if not isinstance(uri, str) or not uri or len(uri) > _MAX_URI:
        raise AppCallRefused("invalid_uri", "resources/read needs a uri")
    client = get_client(server)
    if client is None or not available(client):
        raise AppCallRefused("server_unavailable", f"MCP server '{server}' is not connected")
    try:
        contents = await client.read_resource(uri)
    except Exception as exc:  # noqa: BLE001 — the server's failure goes back to the view
        raise AppCallRefused("read_failed", f"'{server}' could not read {uri}: {type(exc).__name__}") from None
    if len(json.dumps(contents, default=str)) > MAX_READ_CHARS:
        raise AppCallRefused("too_large", f"{uri} is larger than a view may read")
    return {"contents": contents}


# -- what a view tells the model ---------------------------------------------

#: The most of one view's context that reaches the model.
MAX_CONTEXT_CHARS = 16 * 1024


def context_text(server: str, tool_name: str, content: Any, structured: Any) -> str:
    """The note a view's ``ui/update-model-context`` becomes, secrets removed.

    Text blocks are kept, other blocks are named by type; structured content
    goes as JSON. Cut to :data:`MAX_CONTEXT_CHARS`. "" when it says nothing.
    """
    from openprogram.models.auth.redaction import redact_text, redact_value

    parts: list[str] = []
    for block in content if isinstance(content, list) else ():
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
            parts.append(block["text"])
        elif isinstance(block, dict) and isinstance(block.get("type"), str):
            parts.append(f"[{block['type'][:40]} content not shown]")
    if isinstance(structured, dict) and structured:
        parts.append(json.dumps(redact_value(structured), ensure_ascii=False, default=str))
    body = redact_text("\n\n".join(p for p in parts if p.strip()))
    if not body.strip():
        return ""
    if len(body) > MAX_CONTEXT_CHARS:
        body = body[:MAX_CONTEXT_CHARS] + "…"
    return (f"The {tool_name} view from the MCP server {server}, shown in this conversation, "
            f"reports what it shows now:\n{body}")


def update_model_context(session_id: str, server: str, tool_name: str, view_id: Any,
                         content: Any, structured: Any) -> None:
    """Keep a view's latest context for the conversation's next turn.

    Each update replaces that view's earlier one; an empty one withdraws it.
    """
    from openprogram.runtime.conversation.view_context import put_view_context

    view = view_id if isinstance(view_id, str) and view_id else tool_name
    key = f"{server}\u0000{view}"[:512]
    put_view_context(session_id, key, context_text(server, tool_name, content, structured))


__all__ = [
    "AppCallRefused", "CLIENT_SETTINGS", "EXTENSION_ID", "MIME_TYPE",
    "app_payload", "app_view", "call_from_app", "content_security_policy", "context_text",
    "normalize_csp", "normalize_origin", "raw_result", "read_for_app", "resource_uri",
    "update_model_context", "valid_payload", "visibility", "with_result",
]
