"""Run a registered Program by its name.

A call of this tool names a Program and its arguments, and is a call of that
Program too: its permission, the hooks and what the Program takes hold as for
a direct call (``ToolProfile.named_call``, ``GuardedToolCall.named``), and in
a chat the Program runs in a process of its own. What is left to do here is
finding the Program, and listing the ones there are.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Mapping

from openprogram.programs._authoring.helpers import (
    is_available_agent_tool,
    read_bool_param,
    read_string_param,
)
from openprogram.programs._host.runtime import function
from openprogram.runtime.permissions import tool_profiles


NAME = "program"

DESCRIPTION = (
    "Run a registered Program by name; a call runs it as a direct call of that "
    "Program would. Call with list_only=true to see the Programs and what each "
    "one takes, then supply program and args. This tool waits for completion."
)

SPEC: dict[str, Any] = {
    "name": NAME,
    "description": DESCRIPTION,
    "parameters": {
        "type": "object",
        "properties": {
            "program": {
                "type": "string",
                "description": "Name of the program to run. Required unless list_only=true.",
            },
            "args": {
                "type": "object",
                "description": "Keyword arguments for the program, as a JSON object. Runtime is auto-injected — do not pass it.",
            },
            "list_only": {
                "type": "boolean",
                "description": "When true, return the catalogue of registered programs instead of running one.",
            },
        },
    },
}

#: What the host gives a Program itself; a value the model passes is dropped.
_GIVEN_BY_HOST = frozenset({"runtime", "exec_runtime", "review_runtime"})


def _program_entries() -> dict[str, Any]:
    """The registered Programs that can be used now, by name."""
    from openprogram.programs._host.runtime import all_tools
    return {
        tool.name: tool for tool in all_tools()
        if getattr(tool, "_is_agent_method", False)
        and callable(getattr(tool, "_python_callable", None))
        and is_available_agent_tool(tool)
    }


def _asked_for(args: Mapping[str, Any]) -> str | None:
    """The name of the Program a call asks to run; ``None`` when it asks for the list, or names none."""
    if read_bool_param(args, "list_only", "listOnly"):
        return None
    return read_string_param(args, "program", "name") or None


def _named_call(args: Mapping[str, Any]) -> tool_profiles.NamedCall | None:
    """The call of a Program that a call of this tool with ``args`` runs."""
    name = _asked_for(args)
    tool = _program_entries().get(name) if name else None
    if tool is None:
        return None
    given = args.get("args")
    arguments = {key: value for key, value in given.items() if key not in _GIVEN_BY_HOST} \
        if isinstance(given, Mapping) else {}
    return tool_profiles.NamedCall(tool, arguments, held_in="args")


def _list_registry() -> str:
    entries = _program_entries()
    if not entries:
        return "No Programs are currently registered."
    lines = [f"# Registered Programs ({len(entries)})\n"]
    for name, tool in sorted(entries.items()):
        description = tool.description.strip().split("\n")[0][:140]
        lines.append(f"- **{name}**({_signature(tool.parameters)}) — {description}")
    return "\n".join(lines)


def _signature(schema: Mapping[str, Any]) -> str:
    """The arguments of a Program in one line: ``topic: string, depth?: integer = 2``."""
    required = set(schema.get("required") or ())
    parts = []
    for name, taken in (schema.get("properties") or {}).items():
        part = f"{name}{'' if name in required else '?'}"
        kind = _kind(taken)
        if kind:
            part += f": {kind}"
        if taken.get("default") is not None:
            part += f" = {json.dumps(taken['default'], ensure_ascii=False)}"
        parts.append(part)
    return ", ".join(parts) or "no args"


def _kind(schema: Mapping[str, Any]) -> str:
    """What values a schema takes, in words; ``null`` is left out, since an optional argument may always be left out."""
    options = schema.get("anyOf") or schema.get("oneOf")
    if options:
        return " | ".join(dict.fromkeys(kind for kind in map(_kind, options) if kind))
    if "enum" in schema:
        return " | ".join(json.dumps(value, ensure_ascii=False) for value in schema["enum"] if value is not None)
    kinds = schema.get("type")
    kinds = [kinds] if isinstance(kinds, str) else list(kinds or ())
    if "array" in kinds and _kind(schema.get("items") or {}):
        kinds[kinds.index("array")] = f"array of {_kind(schema['items'])}"
    return " | ".join(kind for kind in kinds if kind != "null")


def _tool_check_fn() -> bool:
    return bool(_program_entries())


async def execute(
    program: str | None = None,
    args: dict | None = None,
    list_only: bool = False,
    cancel: asyncio.Event | None = None,
    **kw: Any,
) -> Any:
    from openprogram.models.providers.types import ToolCall
    from openprogram.runtime.agent.tool_defaults import host_tool_default
    from openprogram.runtime.tool_calls.call import GuardedToolCall, current_call

    given = {"program": program, "args": args, "list_only": list_only, **kw}
    name = _asked_for(given)
    if name is None:
        # Listing is also the fallback when the model calls without a
        # program name — better than failing silently.
        return _list_registry()
    asked = _named_call(given)
    if asked is None:
        known = ", ".join(sorted(_program_entries())) or "(none)"
        return (
            f"Error: program {name!r} is not registered, or cannot be used now. "
            f"Known: {known}. Call with list_only=true for details."
        )

    call = current_call()
    if call is not None and call.tool.name == NAME and call.named is not None:
        named = call.named
    else:
        # Not run as a tool call (the MCP server runs its tools directly, for one).
        named = GuardedToolCall(asked.tool, ToolCall(id=f"{NAME}:{name}", name=name, arguments=asked.arguments))
        await named.admit()
    with host_tool_default("full"):
        return await named.execute(cancel, off_loop=True)


# Register as an AgentTool. ``execute`` stays a plain callable so any
# existing import-and-call sites keep working; the return value (an
# AgentTool) is discarded — it's already in the registry.
function(
    name=NAME,
    description=DESCRIPTION,
    parameters=SPEC["parameters"],
    toolset=['core'],
    check_fn=_tool_check_fn,
)(execute)

tool_profiles.register(NAME, tool_profiles.ToolProfile(
    named_call=_named_call,
    # Listing, and saying that there is no such Program.
    reads_only=lambda args: _named_call(args or {}) is None,
))

__all__ = ["NAME", "SPEC", "execute", "DESCRIPTION", "_tool_check_fn"]
