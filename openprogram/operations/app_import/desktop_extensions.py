"""The extensions installed in Claude Desktop, as the MCP servers they are.

An extension is an unpacked MCPB bundle: a folder with a ``manifest.json``
that says how its server is started
(github.com/modelcontextprotocol/mcpb, MANIFEST.md). Claude Desktop keeps
them in ``Claude Extensions/<id>`` of its data folder, and what the person
filled in, with whether it is on, in ``Claude Extensions Settings/<id>.json``.
The server is started from that folder and not copied: Claude Desktop updates
it there. A value Claude Desktop stores encrypted cannot be read; its server
is added switched off and names it.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Iterator, Optional

FOLDER = "Claude Extensions"
SETTINGS = "Claude Extensions Settings"
_ENCRYPTED = "__encrypted__:"
_REFERENCE = re.compile(r"\$\{(__dirname|HOME|DESKTOP|DOCUMENTS|DOWNLOADS|pathSeparator|/|user_config\.[\w.-]+)\}")


def _places(folder: Path) -> dict[str, str]:
    home = Path.home()
    return {"__dirname": str(folder), "HOME": str(home), "DESKTOP": str(home / "Desktop"),
            "DOCUMENTS": str(home / "Documents"), "DOWNLOADS": str(home / "Downloads"),
            "pathSeparator": os.sep, "/": os.sep}


def _object(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class _Filled:
    """The variables of one extension with their values."""

    def __init__(self, folder: Path, manifest: dict[str, Any], given: dict[str, Any]) -> None:
        self.places = _places(folder)
        self.fields = _object(manifest.get("user_config"))
        self.given = given

    def value(self, name: str) -> Any:
        """What stands for a variable, ``None`` for one the person has to fill in again."""
        if name in self.places:
            return self.places[name]
        key = name.removeprefix("user_config.")
        value = self.given.get(key)
        if value in (None, ""):
            default = _object(self.fields.get(key)).get("default")
            value = [self.text(str(v)) for v in default] if isinstance(default, list) \
                else self.text(default) if isinstance(default, str) else default
            if value is None and _object(self.fields.get(key)).get("required") is not True:
                value = ""
        if isinstance(value, str) and value.startswith(_ENCRYPTED):
            return None
        return value

    def text(self, written: str) -> str:
        def put(match: re.Match[str]) -> str:
            value = self.value(match[1])
            if value is None:
                return match.group()
            if isinstance(value, bool):
                return str(value).lower()
            return ",".join(map(str, value)) if isinstance(value, list) else str(value)
        return _REFERENCE.sub(put, written)

    def argument(self, written: str) -> list[str]:
        """One argument; a list the person chose becomes one argument for each."""
        whole = _REFERENCE.fullmatch(written)
        value = self.value(whole[1]) if whole else None
        return [str(part) for part in value] if isinstance(value, list) else [self.text(written)]


def _program(folder: Path, command: str) -> str:
    """A program inside the bundle by its whole path, any other as it is written."""
    for name in (command, f"{command}.exe") if sys.platform == "win32" else (command,):
        path = Path(name) if os.path.isabs(name) else folder / name
        if path.is_file():
            return str(path)
    return command


def server(folder: Path, manifest: dict[str, Any], settings: dict[str, Any]) -> Optional[dict[str, Any]]:
    """The extension's server as an entry of ``mcpServers``, ``None`` when it names none for this system."""
    about = _object(manifest.get("server"))
    config = dict(_object(about.get("mcp_config")))
    config.update(_object(_object(config.pop("platform_overrides", None)).get(sys.platform)))
    if not config.get("command") and about.get("type") == "uv" and isinstance(about.get("entry_point"), str):
        config = {**config, "command": "uv", "args": ["run", "--directory", "${__dirname}", about["entry_point"]]}
    if not isinstance(config.get("command"), str):
        return None
    systems = _object(manifest.get("compatibility")).get("platforms")
    if isinstance(systems, list) and systems and sys.platform not in systems:
        return None
    filled = _Filled(folder, manifest, _object(settings.get("userConfig")))
    arguments = [part for written in config.get("args") or [] for part in filled.argument(str(written))]
    return {"command": _program(folder, filled.text(config["command"])), "args": arguments,
            "env": {str(name): filled.text(str(value)) for name, value in _object(config.get("env")).items()},
            "disabled": settings.get("isEnabled") is False}


def read(data: Path, document: Callable[[Path], dict[str, Any]]) -> Iterator[tuple[str, dict[str, Any], Path]]:
    """``(name, server, folder)`` of every extension; ``document`` reads a JSON file and names one it cannot read."""
    try:
        folders = sorted(folder for folder in (data / FOLDER).iterdir() if folder.is_dir())
    except OSError:
        return
    for folder in folders:
        manifest = document(folder / "manifest.json")
        settings = document(data / SETTINGS / f"{folder.name}.json")
        entry = server(folder, manifest, settings) if manifest else None
        if entry is not None:
            yield str(manifest.get("name") or folder.name), entry, folder


__all__ = ["read", "server"]
