"""What an item would bring, as text a person can read before choosing it.

A credential is replaced as in a copy without secrets. For an update the
text comes with its difference to what is here.
"""
from __future__ import annotations

import difflib
import json
from pathlib import Path
from typing import Any, Optional

from openprogram.extensions.mcp.disclosure import shown_address, shown_argument
from openprogram.state.files.text_encoding import text_or_none
from openprogram.state.secrets.removal import is_secret_field_name

from . import plugin_packages
from .bringing import found_items
from .found import (
    COMMAND, HOOK, INSTRUCTIONS, MCP, MEMORY, PLUGIN, RULE_FILE, SKILL, UPDATE, Found, without_secrets,
)
from .journal import Journal
from .hooks import _clean as hook_without_secrets
from .servers import looks_secret
from .writers import Commands, Hooks, Instructions, Servers, Skills, Styles, _block, pending

MAX_FILES = 60
MAX_CHARS = 60_000
_HIDDEN = "[secret]"

Part = dict[str, Any]


def _part(name: str, text: str, before: Optional[str] = None) -> Part:
    part: Part = {"name": name, "text": text[:MAX_CHARS], "cut": len(text) > MAX_CHARS, "diff": ""}
    if before is not None and before != text:
        part["diff"] = "\n".join(difflib.unified_diff(
            before.splitlines(), text.splitlines(), "here now", "after the import", lineterm=""))[:MAX_CHARS]
    return part


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2)


def _server(entry: dict[str, Any]) -> str:
    """A server's configuration with every value that is or may be a credential hidden."""
    shown = {key: value for key, value in entry.items() if key not in ("env", "headers", "auth", "enabled")}
    if "url" in shown:
        shown["url"] = shown_address(shown["url"])
    if "command" in shown:
        shown["command"] = [shown_argument(part) for part in shown["command"]]
    for key in ("env", "headers"):
        if entry.get(key):
            shown[key] = {name: _HIDDEN if value and (is_secret_field_name(name) or looks_secret(str(value))) else value
                          for name, value in entry[key].items()}
    kind = (entry.get("auth") or {}).get("kind")
    if kind and kind != "none":
        shown["auth"] = kind
    return _json(shown)


def _folder(files: dict[str, bytes], before: Optional[dict[str, bytes]]) -> list[Part]:
    parts = []
    for name in sorted(files, key=lambda n: (n != "SKILL.md", n)):
        old = (before or {}).get(name)
        try:
            text = files[name].decode("utf-8")
            # A file that is new in the update is all new lines.
            was = None if before is None else without_secrets(old.decode("utf-8", "replace"))[0] if old else ""
            parts.append(_part(name, text, was))
        except UnicodeDecodeError:
            parts.append({"name": name, "text": "", "cut": False, "diff": "", "bytes": len(files[name])})
    for name in sorted((before or {}).keys() - files.keys()):
        parts.append(_part(name, "", without_secrets(before[name].decode("utf-8", "replace"))[0]))
    return parts


def _plugin(item: Found) -> list[Part]:
    folder: Path = item.payload["folder"]
    names = plugin_packages.files(folder) or {}
    parts = [_part("Files", "\n".join(sorted(names)))]
    if item.payload["manifest"] is not None:
        parts.append(_part("plugin.json", _json(item.payload["manifest"])))
    # What runs programs comes first, then what the model reads.
    first = [n for n in names if n.endswith(("plugin.json", "hooks.json", ".mcp.json", ".lsp.json"))]
    rest = [n for n in names if n.endswith((".md", ".sh", ".py", ".js", ".ps1")) and n not in first]
    for name in [*sorted(first), *sorted(rest)][:MAX_FILES]:
        parts.append(_part(name, without_secrets(text_or_none(folder / name) or "")[0]))
    return parts


def _setting(item: Found) -> list[Part]:
    payload = item.payload
    if "style" in payload:
        before = Styles().here(item.target + ("" if item.target.endswith(".md") else ".md"), item) \
            if item.state == UPDATE else None
        return [_part(f"{item.name}.md", payload["style"][1], before and without_secrets(before)[0])]
    if "rules" in payload:
        title = f"project · permission_rules.{payload['behavior']}" if item.folder else f"tools.permission_rules.{payload['behavior']}"
        return [_part(title, "\n".join(payload["rules"]))]
    if "model" in payload:
        return [_part("last_used_model", "/".join(payload["model"]))]
    title = f"project · {payload['key']}" if item.folder else payload["key"]
    text = str(payload["value"])
    if summary := payload.get("source_summary"):
        text = f"{text}\n# from {summary}"
    replaces = next((str(note["value"]) for note in item.notes if note.get("code") == "replaces" and "value" in note), None)
    return [_part(title, text, before=replaces)]


def preview(ident: str) -> dict[str, Any]:
    """The item ``ident`` with ``parts``: name, text, and for an update the ``diff``. ``LookupError`` when it is gone."""
    item = next((i for i in found_items()[0] if i.id == ident), None)
    if item is None:
        raise LookupError(ident)
    update = item.state == UPDATE
    if item.kind == MCP:
        have = Servers().configs.get(item.target) if update else None
        parts = [_part(f"mcp_servers.json · {item.target}", _server(item.payload.clean),
                       _server(have.to_storage_dict()) if have is not None else None)]
    elif item.kind == SKILL:
        parts = _folder(item.payload[1], Skills().here(item.target, item) if update else None)
    elif item.kind == COMMAND:
        commands = Commands()
        before = commands.here(item.target, item) if update else None
        parts = [_part(item.target, commands.forms_here(item)[1], before and without_secrets(before)[0])]
    elif item.kind == INSTRUCTIONS:
        block = _block(item.id).search(Instructions().text) if update else None
        parts = [_part("AGENTS.md", item.payload[1], without_secrets(block[1])[0] if block else None)]
    elif item.kind == PLUGIN:
        parts = _plugin(item)
    elif item.kind == HOOK:
        former = Hooks().former(item) if update else None
        parts = [_part(f"hooks · {item.payload['event']}", _json(item.payload["clean"]),
                       _json(hook_without_secrets(former)[0]) if former else None)]
    elif item.kind == RULE_FILE:
        parts = [_part(item.name, without_secrets(item.payload.text)[0])]
    elif item.kind == MEMORY:
        records = pending(item, Journal()) or item.payload["records"]
        parts = [_part(item.name, "\n\n".join(clean for _full, clean in records))]
    else:
        parts = _setting(item)
    return {**item.shown(), "parts": parts[:MAX_FILES], "more": max(0, len(parts) - MAX_FILES)}
