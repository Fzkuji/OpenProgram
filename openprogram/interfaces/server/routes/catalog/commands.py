"""Unified slash-command HTTP API.

Replaces / supersedes the older ``/api/plugins/commands`` endpoint
(kept as a thin redirect in ``routes/plugins.py``). Backs the web
composer's slash menu and the CLI's slash dispatcher.
"""
from __future__ import annotations

import asyncio
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse

from .project_scope import requested_project


def _waiting_skills(project: Any) -> list[dict[str, str]]:
    from openprogram.extensions.skills.loader import all_skills
    from openprogram.state.store.project.current import folder_of

    skills = all_skills(folder_of(project))
    usable = {s.name for s in skills if s.trusted}
    return [
        {"name": s.name, "description": s.description, "source": s.source,
         **({"project_id": project.id} if s.source == "project" else {})}
        for s in skills if not s.trusted and (s.source == "project" or s.name not in usable)
    ]


def _invoke(request: Request, body: dict[str, Any]) -> tuple[Any, JSONResponse | None]:
    from openprogram.runtime.commands.dispatch import invoke
    from openprogram.state.store.project.current import folder_of

    session_id = str(body.get("session_id") or "")
    # A chat that is not created yet has no project of its own: the
    # composer names the one it will belong to.
    project, error = requested_project(request, str(body.get("project_id") or ""), session_id)
    if error is not None:
        return None, error
    cwd = body.get("cwd")
    return invoke(str(body.get("text") or "").strip(), session_id=session_id,
                  cwd=cwd if isinstance(cwd, str) else None, project=folder_of(project)), None


def register(app):
    @app.get("/api/commands")
    def list_commands_api(request: Request, source: str | None = None,
                          include_hidden: bool = False,
                          project_id: str = "", session_id: str = ""):
        """Flattened, override-resolved list of every command the
        system knows about, with those of the project ``project_id`` names
        or ``session_id`` belongs to. ``?source=plugin`` filters to one bucket.
        """
        from openprogram.runtime import commands as _cmd
        from openprogram.state.store.project.current import folder_of
        project, error = requested_project(request, project_id, session_id)
        if error is not None:
            return error
        items = _cmd.list_all(include_hidden=include_hidden, project=folder_of(project))
        if source:
            items = [s for s in items if s.source == source]
        return JSONResponse(content={
            "commands": [s.to_view() for s in items],
            # No commands: the menu leads from these to their page, where the
            # person can read and trust them.
            "untrusted_skills": _waiting_skills(project),
            "sources": _cmd.SOURCE_ORDER,
        })

    @app.get("/api/commands/{name}")
    def get_command_api(name: str, request: Request, project_id: str = "", session_id: str = ""):
        from openprogram.runtime import commands as _cmd
        from openprogram.state.store.project.current import folder_of
        project, error = requested_project(request, project_id, session_id)
        if error is not None:
            return error
        spec = _cmd.get(name, project=folder_of(project))
        if spec is None:
            return JSONResponse(content={"error": f"unknown: {name}"},
                                status_code=404)
        view = spec.to_view()
        view["body"] = spec.raw.body if spec.raw else ""
        return JSONResponse(content=view)

    @app.post("/api/commands/invoke")
    async def invoke_command_api(body: dict[str, Any], request: Request):
        """Render a command body for a given args string. Caller (web
        websocket_actions) is responsible for actually posting the rendered
        text to the agent — this endpoint only resolves + renders.

        For MCP-sourced commands the rendering happens on the remote
        server: dispatch returns ``kind="mcp_prompt"`` plus the
        server / prompt name and we round-trip through the MCP client
        to fetch the message blocks, flattening them into plain text
        before returning.
        """
        res, error = await asyncio.to_thread(_invoke, request, body)
        if error is not None:
            return error

        rendered = res.rendered
        if res.ok and res.kind == "mcp_prompt":
            info = res.local_handler or {}
            rendered = await _render_mcp_prompt(info)
            kind = "prompt"   # caller treats it like any other prompt
        else:
            kind = res.kind

        return JSONResponse(content={
            "ok": res.ok and bool(rendered or res.kind != "mcp_prompt"),
            "kind": kind,
            "rendered": rendered,
            "context": res.context,
            "agent": res.agent,
            "model": res.model,
            "effort": res.effort,
            "allowed_tools": res.allowed_tools,
            "error": res.error,
            "command": res.command_name,
            "source": res.source,
        })


async def _render_mcp_prompt(info: dict[str, Any]) -> str:
    """Call the live MCP client's get_prompt and flatten the result
    into one plain-text body suitable for dropping into the textarea.
    """
    server = (info or {}).get("server")
    prompt = (info or {}).get("prompt")
    raw_args = (info or {}).get("raw_args") or ""
    declared = (info or {}).get("declared") or []
    if not server or not prompt:
        return ""

    from openprogram.extensions.mcp.registry import available, get_client
    from openprogram.runtime.commands.template import parse_args

    client = get_client(server)
    if client is None or not available(client):
        return ""

    positional = parse_args(raw_args)
    args: dict[str, Any] = {}
    for i, spec in enumerate(declared):
        name = spec.get("name") if isinstance(spec, dict) else None
        if not name:
            continue
        if i < len(positional):
            args[name] = positional[i]

    try:
        result = await client.get_prompt(prompt, args)
    except Exception as e:  # noqa: BLE001
        return f"[mcp-prompt error: {type(e).__name__}: {e}]"

    return _flatten_prompt_messages(result)


def _flatten_prompt_messages(result: dict[str, Any]) -> str:
    """Best-effort: walk the ``messages`` array and pull out text
    blocks. MCP message content can be a string, a dict with a
    ``text`` field, or a list of such blocks."""
    messages = (result or {}).get("messages") or []
    out: list[str] = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, str):
            out.append(content)
            continue
        if isinstance(content, dict):
            content = [content]
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                    out.append(blk["text"])
                elif isinstance(blk, str):
                    out.append(blk)
    return "\n\n".join(s for s in out if s)
