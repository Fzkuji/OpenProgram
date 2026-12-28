"""Translate between MCP wire types and our AgentTool framework types.

Pure helpers — no global state, no I/O beyond what's already opened
by the caller. Three concerns live here:

  * **Tool name mangling** — :func:`namespace_tool_name` prefixes a
    remote tool with its server name so cross-server collisions
    don't clobber the registry, and keeps long names apart.
  * **Input schema normalisation** — :func:`normalize_input_schema`
    coerces the JSON Schema MCP gives us into the shape our
    framework expects on ``AgentTool.parameters``.
  * **Result conversion** — :func:`convert_call_result` maps an
    MCP :class:`~mcp.types.CallToolResult` (text / image / resource
    blocks) into our :class:`~openprogram.agent.types.AgentToolResult`.

Why split from :mod:`.registry`: lifecycle (load / shutdown /
``_main_loop`` capture) is the manager's job; format translation is
stateless. Two files each focused on one concern keeps either side
short and testable without dragging the other in.
"""
from __future__ import annotations

import copy
import hashlib
import logging
import re
from typing import Any, Optional

from mcp.types import (
    AudioContent,
    BlobResourceContents,
    CallToolResult,
    EmbeddedResource,
    ImageContent as MCPImageContent,
    ResourceLink,
    TextContent as MCPTextContent,
    Tool,
)

from openprogram.models.providers.types import AgentTool, AgentToolResult
from openprogram.models.providers.types import ImageContent, TextContent
from openprogram.runtime import program_host

from . import background
from .client import MCPClient
from .config import LOCAL
from .progress import ProgressUpdates
from .scope import serves_here

_log = logging.getLogger(__name__)


def build_remote_tool(client: MCPClient, tool: Tool) -> Optional[AgentTool]:
    """Build an ``AgentTool`` for one MCP tool without registering globally.

    Returns ``None`` if the tool is app-only (``visibility`` excludes
    ``"model"``) or its ``inputSchema`` cannot be coerced into an object
    schema.
    """
    namespaced = namespace_tool_name(client.config.name, tool.name)
    description = (tool.description or tool.title or namespaced).strip()
    from .apps import visibility
    if "model" not in visibility(tool):
        # A tool only its view calls (MCP Apps ``visibility: ["app"]``) is not
        # offered to the model; ``apps.call_from_app`` runs it.
        return None

    parameters = normalize_input_schema(tool.inputSchema)
    if parameters is None:
        _log.warning("tool '%s' has unusable inputSchema — skipping", namespaced)
        return None

    # Capture client + raw tool name in the closure. The wrapper
    # adheres to the AgentTool execute contract: (call_id, args,
    # cancel_event, on_update_cb) -> AgentToolResult.
    async def _execute(call_id: str,
                        args: dict[str, Any],
                        cancel_event,
                        on_update_cb) -> AgentToolResult:
        import asyncio
        from .apps import app_view, resource_uri, with_result
        if not serves_here(client.config):
            return AgentToolResult(
                content=[TextContent(text=f"[mcp error] {client.config.name} is set up for another project only")],
                details={"mcp_server": client.config.name}, is_error=True)
        # A tool with a view (MCP Apps): the view is read while the call
        # runs and shown as its progress, so the card has it, with the
        # call's input, before the result lands.
        view_task = asyncio.ensure_future(app_view(client, tool)) if resource_uri(tool) else None
        updates = ProgressUpdates(on_update_cb) if on_update_cb else None
        call_task = asyncio.ensure_future(background.call(client, tool, args, updates))
        try:
            if view_task is not None:
                await asyncio.wait({view_task, call_task}, return_when=asyncio.FIRST_COMPLETED)
                if view_task.done() and not call_task.done() and view_task.result() and on_update_cb:
                    on_update_cb(AgentToolResult(content=[], details={"mcp_app": view_task.result()}))
            result = await call_task
        except asyncio.CancelledError:
            for task in (view_task, call_task):
                if task is not None:
                    task.cancel()
            raise
        except Exception as e:  # noqa: BLE001
            if view_task is not None:
                view_task.cancel()
            failure = f"{type(e).__name__}: {e}"
            return AgentToolResult(
                content=[TextContent(text=(
                    # What the server answered can be part of the failure's text.
                    f"{_untrusted_notice(failure, client.config.name, tool.name)}"
                    f"[mcp error] {client.config.name}__{tool.name}: {failure}"
                ))],
                details={"mcp_server": client.config.name},
                is_error=True,
            )
        finally:
            if updates is not None:
                updates.close()
        if isinstance(result, background.Moved):
            if view_task is not None:
                view_task.cancel()
            return AgentToolResult(
                content=[TextContent(text=(
                    f"{namespaced} is still running. It goes on in the background as session ID {result.session_id}, "
                    "and you will be given its result when it ends. Continue with other work; if nothing else is "
                    "left, end your turn. write_stdin with this session ID and empty chars waits for it."
                ))],
                details={"mcp_server": client.config.name, "mcp_tool": tool.name,
                         "background_session": result.session_id},
            )
        converted = convert_call_result(result, server=client.config.name,
                                        tool_name=tool.name)
        view = await view_task if view_task is not None else None
        if view is not None:
            converted.details["mcp_app"] = with_result(view, result)
        return converted

    meta = tool.meta if isinstance(getattr(tool, "meta", None), dict) else {}
    always_load_tool = (
        client.config.always_load
        or meta.get("anthropic/alwaysLoad") is True
    )
    # Optional per-tool search hint — a short capability phrase that
    # tool_search's BM25 keyword matcher ranks against.
    search_hint = meta.get("anthropic/searchHint")
    if isinstance(search_hint, str):
        search_hint = " ".join(search_hint.split()).strip() or None
    else:
        search_hint = None

    raw_out_schema = getattr(tool, "outputSchema", None)
    output_schema = copy.deepcopy(raw_out_schema) if isinstance(raw_out_schema, dict) else None

    agent_tool = AgentTool(
        name=namespaced,
        description=description,
        parameters=parameters,
        label=namespaced,
        execute=_execute,
        output_schema=output_schema,
    )
    setattr(agent_tool, "_mcp_server", client.config.name)
    setattr(agent_tool, "_mcp_raw_tool_name", tool.name)
    setattr(agent_tool, "_search_hint", search_hint)
    setattr(agent_tool, "_sends_on_behalf", sends_on_behalf(tool))
    setattr(agent_tool, "_mcp_annotations", getattr(tool, "annotations", None))
    setattr(agent_tool, "_may_change_files", may_change_files(tool, client.config))
    setattr(agent_tool, "_mcp_always_load", always_load_tool)
    return agent_tool


#: How much of a server's own instructions reaches the model.
_MAX_INSTRUCTIONS = 2048


def register_remote_tool(client: MCPClient, tool: Tool) -> Optional[str]:
    """Wrap one MCP tool as an AgentTool + register globally after supply-chain pinning verification.

    Returns the registered AgentTool name, or ``None`` if the tool's
    input schema couldn't be coerced into a usable parameters dict or was
    quarantined/rejected by MCP supply-chain verification.
    """
    built = build_remote_tool(client, tool)
    if built is None:
        return None

    ws_id = "default"
    try:
        from openprogram.models.usage.context import current_usage_context

        uctx = current_usage_context()
        ws_id = str(uctx.workspace_id or uctx.tenant_id or "default").strip() or "default"
    except Exception:
        ws_id = "default"

    from openprogram.state.safeguards.mcp_supply_chain import resolve_mcp_pin_policy

    pin_sha256 = ""
    if resolve_mcp_pin_policy(ws_id).mode != "off":
        from .pinning import verify_remote_mcp_tool

        verification = verify_remote_mcp_tool(client.config.name, tool, workspace_id=ws_id)
        if not verification.allowed:
            _log.warning(
                "MCP tool '%s' blocked by supply-chain pinning (%s: %s)",
                built.name,
                verification.status,
                verification.reason,
            )
            try:
                program_host.host().unregister(
                    built.name,
                    reason=f"MCP supply-chain quarantine ({verification.event_kind})",
                )
            except Exception:
                _log.debug("unregister skipped for blocked MCP tool %s", built.name, exc_info=True)
            return None
        pin_sha256 = verification.observed_sha256

    # Deferred-loading policy (mirrors claude-code's isDeferredTool):
    #
    #   1. The whole MCP server can opt out via `always_load=true` in
    #      its config — every tool ships its full schema from turn 1.
    #   2. Per-tool, the remote may signal opt-out via
    #      `_meta['anthropic/alwaysLoad'] == true` — same key claude-code
    #      uses, so MCP servers written for it work here unchanged.
    #   3. Otherwise defer: only the name lands in the system-prompt
    #      catalog, the LLM fetches the schema via `tool_search` when
    #      it actually wants to use the tool. This is what keeps a
    #      35-tool Linear server from blowing 20k tokens per request.
    always_load_tool = bool(getattr(built, "_mcp_always_load", False))

    agent_tool = program_host.host().build_and_register_tool(
        name=built.name,
        description=built.description,
        parameters=built.parameters,
        label=built.label,
        execute=built.execute,
        toolsets=["mcp", f"mcp:{client.config.name}"],
        defer=not always_load_tool,
        check_fn=(lambda: serves_here(client.config)) if getattr(client.config, "projects", None) else None,
    )
    # Sidecar attrs for the MCP origin + search hint — the dispatcher
    # and any future ToolSearch keyword mode reach in through these.
    setattr(agent_tool, "_mcp_server", getattr(built, "_mcp_server", client.config.name))
    setattr(agent_tool, "_mcp_raw_tool_name", getattr(built, "_mcp_raw_tool_name", tool.name))
    setattr(agent_tool, "_search_hint", getattr(built, "_search_hint", None))
    setattr(agent_tool, "_sends_on_behalf", getattr(built, "_sends_on_behalf", False))
    setattr(agent_tool, "_mcp_annotations", getattr(built, "_mcp_annotations", None))
    setattr(agent_tool, "_may_change_files", getattr(built, "_may_change_files", None))
    instructions = getattr(client, "instructions", "")[:_MAX_INSTRUCTIONS]
    setattr(agent_tool, "_mcp_instructions", instructions)
    # In the system prompt only for a server the person set to be always
    # loaded; a tool its server marked so (``_meta``) does not bring them.
    setattr(agent_tool, "_mcp_prompt_instructions", instructions if client.config.always_load else "")
    setattr(agent_tool, "_mcp_pin_sha256", pin_sha256)
    if getattr(built, "output_schema", None) is not None:
        setattr(agent_tool, "output_schema", copy.deepcopy(built.output_schema))
    return built.name


# Verbs that put something in front of other people. A read verb first
# ("get_posts", "list_messages") or ``readOnlyHint`` rules a tool out.
_SEND_VERBS = frozenset({
    "send", "reply", "respond", "post", "publish", "forward", "invite",
    "share", "comment", "tweet", "broadcast", "notify", "dm",
})
_CREATE_VERBS = frozenset({"create", "add", "new", "write", "compose"})
_OUTBOUND_NOUNS = frozenset({
    "message", "messages", "email", "emails", "mail", "comment", "comments",
    "reply", "post", "posts", "tweet", "invite", "invitation", "dm",
})
_READ_VERBS = frozenset({
    "get", "list", "read", "search", "fetch", "find", "query", "view",
    "describe", "count", "check", "lookup",
})


def _name_tokens(name: str) -> list[str]:
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name or "")
    return [token for token in re.split(r"[^A-Za-z0-9]+", spaced.lower()) if token]


def sends_on_behalf(tool: Tool) -> bool:
    """An MCP tool that sends, posts or replies for the user: "send_email",
    "chat.postMessage", "create_comment". Drafts ("create_draft") and reads
    are not; a tool that declares ``readOnlyHint`` never is."""
    annotations = getattr(tool, "annotations", None)
    if getattr(annotations, "readOnlyHint", None) is True:
        return False
    tokens = _name_tokens(getattr(tool, "name", "") or "")
    if not tokens or tokens[0] in _READ_VERBS:
        return False
    if _SEND_VERBS & set(tokens):
        return True
    return tokens[0] in _CREATE_VERBS and bool(_OUTBOUND_NOUNS & set(tokens[1:]))


#: A first word that says a tool only looks, unless one of :data:`_CHANGE_VERBS` follows ("find_and_replace").
_LOOK_VERBS = frozenset({"get", "list", "read", "search", "find", "view", "describe", "count", "lookup"})
_CHANGE_VERBS = frozenset({
    "add", "append", "apply", "build", "change", "convert", "copy", "create", "delete", "download", "edit", "exec",
    "execute", "export", "fix", "format", "generate", "init", "insert", "install", "make", "merge", "modify", "move",
    "new", "patch", "post", "pull", "push", "put", "remove", "rename", "replace", "run", "save", "set", "sync",
    "update", "upsert", "write",
})


def may_change_files(tool: Tool, config: Any) -> bool:
    """Whether a call can change files of this computer, which an MCP tool never reports.

    Not when the server says the tool only reads, or runs on another
    computer; and not when the tool's name says that it only looks and the
    server does not say otherwise.
    """
    from urllib.parse import urlsplit

    from openprogram.host.machines.here import is_loopback

    reads = getattr(getattr(tool, "annotations", None), "readOnlyHint", None)
    if reads is True:
        return False
    url = getattr(config, "url", "") if getattr(config, "type", LOCAL) != LOCAL else ""
    if url and not is_loopback(urlsplit(url).hostname):
        return False
    tokens = _name_tokens(getattr(tool, "name", "") or "")
    return reads is False or not tokens or tokens[0] not in _LOOK_VERBS or not _CHANGE_VERBS.isdisjoint(tokens)


#: The longest tool name OpenAI and Anthropic take.
_MAX_TOOL_NAME = 64


def namespace_tool_name(server: str, tool: str) -> str:
    """``{server}__{tool}`` in the characters providers accept in a tool name.

    Anything outside ``[A-Za-z0-9_-]`` becomes ``_``. A name that is too long,
    or that has letters no provider accepts, ends in a hash of the whole name:
    without it two such tools of one server get the same name and one of them
    is lost.
    """
    name = re.sub(r"[^A-Za-z0-9_-]", "_", f"{server}__{tool}")
    if len(name) <= _MAX_TOOL_NAME and f"{server}{tool}".isascii():
        return name
    digest = hashlib.sha256(f"{server}\0{tool}".encode("utf-8", "surrogatepass")).hexdigest()[:8]
    return f"{name[:_MAX_TOOL_NAME - len(digest) - 1]}_{digest}"


_PRESERVED_SCHEMA_KEYS = (
    "$defs",
    "definitions",
    "anyOf",
    "oneOf",
    "allOf",
    "additionalProperties",
    "$schema",
)


def normalize_input_schema(schema: Optional[dict]) -> Optional[dict]:
    """Coerce an MCP tool's ``inputSchema`` into the AgentTool
    parameters format.

    MCP tools provide a JSON-schema object directly. We require it to
    be either an object schema (``type: "object"``) or an empty
    no-args descriptor. Anything else (mainly bad servers) is
    rejected — returning ``None`` makes :func:`register_remote_tool`
    skip the tool with a warning.
    """
    if schema is None:
        return {"type": "object", "properties": {}}
    if not isinstance(schema, dict):
        return None
    if schema.get("type", "object") != "object":
        return None
    # Deep-copy nested structures and preserve standard JSON Schema keywords
    # ($defs, definitions, composition keywords, additionalProperties, $schema)
    # so Pydantic/FastMCP $ref schemas remain intact and isolated across tools.
    out: dict[str, Any] = {"type": "object"}
    props = schema.get("properties")
    if isinstance(props, dict):
        out["properties"] = copy.deepcopy(props)
    else:
        out["properties"] = {}
    required = schema.get("required")
    if isinstance(required, list):
        out["required"] = [str(x) for x in required]
    for key in _PRESERVED_SCHEMA_KEYS:
        if key not in schema:
            continue
        val = schema[key]
        if key in ("$defs", "definitions") and not isinstance(val, dict):
            continue
        if key in ("anyOf", "oneOf", "allOf") and not isinstance(val, list):
            continue
        if key == "additionalProperties" and not isinstance(val, (bool, dict)):
            continue
        if key == "$schema" and not isinstance(val, str):
            continue
        out[key] = copy.deepcopy(val)
    return out


def _untrusted_notice(text: str, server: str, tool_name: str) -> str:
    from openprogram.runtime.security.injection import format_untrusted_warning

    return format_untrusted_warning(text, source=f"MCP server '{server}' tool '{tool_name}'")


def _decoded_size(data: str) -> int:
    return len(data) * 3 // 4 - data[-2:].count("=")


def _resource_content(resource: Any) -> Any:
    if isinstance(resource, BlobResourceContents):
        mime = resource.mimeType or "application/octet-stream"
        if mime.startswith("image/"):
            # One that cannot be shown becomes a line naming its file (``loop.tool_images``).
            return ImageContent(data=resource.blob, mime_type=mime)
        return TextContent(text=f"[resource: {resource.uri} ({mime}, {_decoded_size(resource.blob)} bytes, not shown)]")
    return TextContent(text=f"[resource: {resource.uri}]\n{resource.text}")


def convert_call_result(result: CallToolResult,
                         *, server: str,
                         tool_name: str) -> AgentToolResult:
    """Translate MCP content blocks → AgentToolResult content.

    MCP supports ``text`` / ``image`` / ``resource`` content blocks
    plus an ``isError`` flag. Text and images go straight through, and so
    does what an embedded resource holds: a server that returns a file or a
    page puts it there. Bytes that are no image are named, not sent.
    """
    out_content: list[Any] = []
    for block in result.content:
        if isinstance(block, MCPTextContent):
            out_content.append(TextContent(text=block.text))
        elif isinstance(block, MCPImageContent):
            out_content.append(ImageContent(
                data=block.data,
                mime_type=block.mimeType or "image/png",
            ))
        elif isinstance(block, EmbeddedResource):
            out_content.append(_resource_content(block.resource))
        elif isinstance(block, ResourceLink):
            about = ", ".join(part for part in (block.title or block.name, block.mimeType, block.description) if part)
            out_content.append(TextContent(text=f"[resource link: {block.uri}{f' ({about})' if about else ''}]"))
        elif isinstance(block, AudioContent):
            out_content.append(TextContent(text=f"[audio: {block.mimeType}, {_decoded_size(block.data)} bytes, not shown]"))
        else:
            # Forward-compatible: any new MCP content type renders as
            # its repr so the LLM at least sees that something was
            # returned. Better than silently dropping it.
            out_content.append(TextContent(text=repr(block)))

    structured = getattr(result, "structuredContent", None)
    has_nonempty_content = any(
        (isinstance(b, TextContent) and bool(b.text)) or not isinstance(b, TextContent)
        for b in out_content
    )
    if isinstance(structured, (dict, list)) and not has_nonempty_content:
        import json as _json

        out_content = [TextContent(text=_json.dumps(structured, ensure_ascii=False, default=str))]

    if not out_content:
        out_content.append(TextContent(text=""))

    details: dict[str, Any] = {"mcp_server": server, "mcp_tool": tool_name}
    if isinstance(structured, (dict, list)):
        details["structured_content"] = structured
    text_parts = [block.text for block in out_content if isinstance(block, TextContent) and block.text]
    if text_parts:
        notice = _untrusted_notice("\n".join(text_parts), server, tool_name)
        if notice:
            out_content.insert(0, TextContent(text=notice.rstrip()))
            details["prompt_injection_flagged"] = True

    return AgentToolResult(
        content=out_content,
        details=details,
        is_error=bool(result.isError),
    )
