"""What each local MCP server last listed, kept so that it need not run to be offered.

One file per server in ``<state_dir>/mcp/tools``: its tools, its own
instructions, its prompts and whether it runs calls as tasks, with a
fingerprint of the configuration that gave them. The registry lists a server
from here and leaves the start to the first request (Codex starts optional
local servers with a known tool list the same way). An entry of another
configuration or older than :data:`MAX_AGE_SECONDS` is not used: the server is
then started with OpenProgram, which writes the entry again.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, Optional

from mcp.types import Tool

from openprogram.state import paths as _paths

from .config import LOCAL, MCPServerConfig

_log = logging.getLogger(__name__)

MAX_AGE_SECONDS = 7 * 24 * 3600.0
#: An unchanged entry is written again only to stay young.
_REWRITE_SECONDS = 24 * 3600.0
#: What decides which tools a command lists.
_FINGERPRINT_FIELDS = ("command", "cwd", "env", "sandbox", "network_domains", "writable_roots", "resource_quotas")

#: Per server the content last written by this process and when.
_written: dict[str, tuple[str, float]] = {}


@dataclass(frozen=True)
class KnownServer:
    tools: list[Tool]
    instructions: str
    prompts: list[dict]
    serves_tasks: bool


def _path(name: str) -> Path:
    digest = hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()[:8]
    readable = re.sub(r"[^A-Za-z0-9_-]", "_", name)[:48]
    return _paths.get_state_dir() / "mcp" / "tools" / f"{readable}-{digest}.json"


def fingerprint(config: MCPServerConfig) -> str:
    stored = config.to_storage_dict()
    relevant = {field: stored.get(field) for field in _FINGERPRINT_FIELDS}
    return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode("utf-8")).hexdigest()


def load(config: MCPServerConfig) -> Optional[KnownServer]:
    """What ``config``'s server last listed, or None when it has to be started to know."""
    try:
        entry = json.loads(_path(config.name).read_bytes())
        if entry["fingerprint"] != fingerprint(config) or not 0 <= time.time() - entry["saved_at"] < MAX_AGE_SECONDS:
            return None
        return KnownServer(
            tools=[Tool.model_validate(tool) for tool in entry["tools"]],
            instructions=str(entry.get("instructions") or ""),
            prompts=[prompt for prompt in entry.get("prompts") or () if isinstance(prompt, dict)],
            serves_tasks=bool(entry.get("serves_tasks")),
        )
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        _log.info("the kept tool list of MCP server '%s' is not usable", config.name, exc_info=True)
        return None


def save(client: Any) -> None:
    """Keep what a connected local server lists."""
    try:
        config = client.config
        if config.type != LOCAL or not client.is_ready:
            return
        entry = {
            "fingerprint": fingerprint(config),
            "tools": [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in client.tools],
            "instructions": client.instructions,
            "prompts": client.prompts,
            "serves_tasks": client.serves_tasks,
        }
        content = hashlib.sha256(json.dumps(entry, sort_keys=True).encode("utf-8")).hexdigest()
        path, now = _path(config.name), time.time()
        before = _written.get(str(path))
        if before is not None and before[0] == content and now - before[1] < _REWRITE_SECONDS:
            return
        from openprogram.state.files.private import _private_atomic_write

        root = _paths.get_state_dir()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({**entry, "saved_at": now}, ensure_ascii=False).encode("utf-8")
        _private_atomic_write(path, lambda handle: handle.write(payload), root=root)
        _written[str(path)] = (content, now)
    except Exception:  # noqa: BLE001 - without an entry the server starts with OpenProgram
        _log.warning("the tool list of an MCP server was not kept", exc_info=True)


def forget(name: str) -> None:
    """The server was removed from the configuration."""
    path = _path(name)
    _written.pop(str(path), None)
    try:
        path.unlink(missing_ok=True)
    except OSError:
        _log.debug("the kept tool list of MCP server '%s' was not removed", name, exc_info=True)


__all__ = ["KnownServer", "MAX_AGE_SECONDS", "fingerprint", "forget", "load", "save"]
