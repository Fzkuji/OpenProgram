"""Standalone ``openprogram-sessions`` MCP configuration wiring, decoupled from Model Gateway.

Writes and removes ONLY the ``openprogram-sessions`` MCP server entry in each
supported external client's native MCP configuration file — without touching
``ANTHROPIC_BASE_URL``, ``OPENAI_BASE_URL``, model provider routing, or any
other user settings, comments, or sibling MCP servers.

Supported targets:
  - ``claude_code``    (``~/.claude.json`` — ``mcpServers`` Streamable HTTP ``url``)
  - ``codex``          (``~/.codex/config.toml`` — ``[mcp_servers.openprogram-sessions]``)
  - ``antigravity``    (``~/.gemini/antigravity/mcp_config.json`` — ``mcpServers`` ``serverUrl``)
  - ``cursor``         (``~/.cursor/mcp.json`` — ``mcpServers`` Streamable HTTP ``url``)
  - ``gemini_cli``     (``~/.gemini/settings.json`` — ``mcpServers`` Streamable HTTP ``httpUrl``)
  - ``claude_desktop`` (``claude_desktop_config.json`` — ``mcpServers`` stdio bridge
                        ``python -m openprogram.models.gateway.mcp.serve sessions``)
"""
from __future__ import annotations

import os
import shutil
import sys
import threading
from pathlib import Path
from typing import Any, Optional

from .. import edit, keys
from ..address import worker_base_url
from ..edit import ConfigText, ConfigUnreadable
from ..edit.jsonc import jsonc_edit, jsonc_load
from ..edit.toml_text import toml_edit, toml_load
from ..mcp import serve as mcp_serve
from . import all_agents, desktop_dirs, find as find_gateway_agent

MCP_NAME = "sessions"
SERVER_NAME = "openprogram-sessions"
STDIO_BRIDGE_MODULE = "openprogram.models.gateway.mcp.serve"

TARGETS: tuple[str, ...] = (
    "claude_code",
    "codex",
    "antigravity",
    "cursor",
    "gemini_cli",
    "claude_desktop",
)

TARGET_LABELS: dict[str, str] = {
    "claude_code": "Claude Code",
    "codex": "Codex",
    "antigravity": "Antigravity",
    "cursor": "Cursor",
    "gemini_cli": "Gemini CLI",
    "claude_desktop": "Claude Desktop",
}

_ALIASES: dict[str, str] = {
    "claude_code": "claude_code",
    "claude-code": "claude_code",
    "claude": "claude_code",
    "codex": "codex",
    "codex_cli": "codex",
    "codex-cli": "codex",
    "antigravity": "antigravity",
    "antigravity-app": "antigravity",
    "agy": "antigravity",
    "agy-app": "antigravity",
    "cursor": "cursor",
    "cursor-agent": "cursor",
    "cursor_agent": "cursor",
    "gemini_cli": "gemini_cli",
    "gemini-cli": "gemini_cli",
    "gemini": "gemini_cli",
    "claude_desktop": "claude_desktop",
    "claude-desktop": "claude_desktop",
}

_lock = threading.Lock()


def normalize_target_id(agent_id: str) -> str:
    """Resolve ``agent_id`` (including hyphenated CLI aliases) to a canonical target id."""
    folded = (agent_id or "").strip().lower()
    resolved = _ALIASES.get(folded)
    if resolved is None:
        raise ValueError(
            f"unknown bus MCP target {agent_id!r} (expected one of: {', '.join(TARGETS)})"
        )
    return resolved


def _normalize_base_url(base_url: Optional[str] = None) -> str:
    raw = (base_url or "").strip()
    if not raw:
        raw = worker_base_url(stable=True)
    return raw.rstrip("/")


def sessions_mcp_url(base_url: Optional[str] = None) -> str:
    """Return ``<base_url>/gateway/mcp/openprogram/sessions``."""
    return mcp_serve.address(_normalize_base_url(base_url), MCP_NAME)


def _token_for_target(agent_id: str) -> str:
    """Return a valid gateway auth token for ``agent_id``.

    Agents registered in ``models.gateway.agents.MODULES`` receive their
    per-agent HMAC token (``keys.token_for``) so ``attribution`` logs calls
    under their agent id. Targets outside ``MODULES`` (``cursor``,
    ``gemini_cli``) use ``keys.gateway_key()`` because ``keys.agent_of_key``
    validates agent tokens strictly against ``all_agents()``.
    """
    known_ids = {agent.id for agent in all_agents()}
    if agent_id in known_ids:
        return keys.token_for(agent_id)
    return keys.gateway_key()


def _resolve_home(home: Path | str | None) -> tuple[Path, bool]:
    if home is not None:
        return Path(home).expanduser(), True
    return Path.home(), False


def _config_path_for(agent_id: str, home: Path | str | None = None) -> Path:
    h, explicit_home = _resolve_home(home)
    if agent_id == "claude_code":
        if not explicit_home and os.environ.get("CLAUDE_CONFIG_DIR"):
            from . import claude_code as cc_mod
            return cc_mod.claude_global(cc_mod.home(), user_home=h, own=False)
        legacy = h / ".claude" / ".config.json"
        try:
            if legacy.is_file() and legacy.stat().st_size > 0:
                return legacy
        except OSError:
            pass
        return h / ".claude.json"
    if agent_id == "codex":
        if not explicit_home and os.environ.get("CODEX_HOME"):
            return Path(os.environ["CODEX_HOME"]).expanduser() / "config.toml"
        return h / ".codex" / "config.toml"
    if agent_id == "antigravity":
        return h / ".gemini" / "antigravity" / "mcp_config.json"
    if agent_id == "cursor":
        return h / ".cursor" / "mcp.json"
    if agent_id == "gemini_cli":
        if not explicit_home and os.environ.get("GEMINI_CLI_HOME"):
            return Path(os.environ["GEMINI_CLI_HOME"]).expanduser() / ".gemini" / "settings.json"
        return h / ".gemini" / "settings.json"
    if agent_id == "claude_desktop":
        dirs = desktop_dirs.find(home=h, environ={} if explicit_home else None)
        return dirs.data / "claude_desktop_config.json"
    raise ValueError(f"unknown bus MCP target {agent_id!r}")


def _is_installed(agent_id: str, cfg_path: Path, home: Path | str | None = None) -> bool:
    h, explicit_home = _resolve_home(home)
    if cfg_path.is_file():
        return True
    if agent_id == "claude_code":
        if (h / ".claude").is_dir():
            return True
        return not explicit_home and shutil.which("claude") is not None
    if agent_id == "codex":
        if cfg_path.parent.is_dir():
            return True
        if explicit_home:
            return False
        gw = find_gateway_agent("codex")
        return bool((gw is not None and gw.installed()) or shutil.which("codex") is not None)
    if agent_id == "antigravity":
        if cfg_path.parent.is_dir() or (h / ".gemini" / "config").is_dir() or (h / ".antigravity").is_dir():
            return True
        if explicit_home:
            return False
        gw = find_gateway_agent("antigravity")
        return bool((gw is not None and gw.installed()) or shutil.which("agy") is not None)
    if agent_id == "cursor":
        if cfg_path.parent.is_dir() or (h / ".local" / "bin" / "cursor-agent").is_file():
            return True
        if explicit_home:
            return False
        return bool(
            shutil.which("cursor") is not None
            or shutil.which("cursor-agent") is not None
            or (sys.platform == "darwin" and Path("/Applications/Cursor.app").is_dir())
        )
    if agent_id == "gemini_cli":
        if cfg_path.parent.is_dir():
            return True
        return not explicit_home and shutil.which("gemini") is not None
    if agent_id == "claude_desktop":
        if cfg_path.parent.is_dir():
            return True
        if explicit_home:
            return False
        gw = find_gateway_agent("claude_desktop")
        return bool(gw is not None and gw.installed())
    return False


def _entry_for(agent_id: str, base_url: str, token: str) -> dict[str, Any]:
    url = sessions_mcp_url(base_url)
    auth_headers = {"Authorization": f"Bearer {token}"}
    if agent_id == "claude_code":
        return {"type": "http", "url": url, "headers": auth_headers}
    if agent_id == "codex":
        return {"url": url, "http_headers": auth_headers}
    if agent_id == "antigravity":
        return {"serverUrl": url, "headers": auth_headers}
    if agent_id == "cursor":
        return {"type": "streamable-http", "url": url, "headers": auth_headers}
    if agent_id == "gemini_cli":
        return {"httpUrl": url, "headers": auth_headers}
    if agent_id == "claude_desktop":
        return {
            "command": sys.executable,
            "args": ["-m", STDIO_BRIDGE_MODULE, MCP_NAME],
            "env": {
                "OPENPROGRAM_URL": _normalize_base_url(base_url),
                "OPENPROGRAM_MCP_KEY": token,
            },
        }
    raise ValueError(f"unknown bus MCP target {agent_id!r}")


def _entry_points_at_base(agent_id: str, entry: Any, base_url: str) -> bool:
    if not isinstance(entry, dict):
        return False
    if entry.get("disabled") is True or entry.get("enabled") is False:
        return False
    norm_base = _normalize_base_url(base_url)
    expected_url = sessions_mcp_url(norm_base)
    if agent_id == "claude_desktop":
        args = entry.get("args")
        env = entry.get("env")
        if not isinstance(entry.get("command"), str) or not entry["command"].strip():
            return False
        if not isinstance(args, list) or STDIO_BRIDGE_MODULE not in args or MCP_NAME not in args:
            return False
        if isinstance(env, dict) and env.get("OPENPROGRAM_URL"):
            return str(env["OPENPROGRAM_URL"]).strip().rstrip("/") == norm_base
        return True
    if agent_id == "antigravity":
        raw_url = entry.get("serverUrl") or entry.get("url") or ""
        return str(raw_url).strip().rstrip("/") == expected_url
    if agent_id == "gemini_cli":
        raw_url = entry.get("httpUrl") or ""
        return str(raw_url).strip().rstrip("/") == expected_url
    raw_url = entry.get("url") or ""
    return str(raw_url).strip().rstrip("/") == expected_url


def _read_doc(agent_id: str, cfg_path: Path) -> tuple[Optional[dict[str, Any]], str]:
    """Return ``(parsed_doc_or_None, error_message)`` without modifying ``cfg_path``."""
    try:
        cfg = ConfigText.read(cfg_path)
    except ConfigUnreadable as exc:
        return None, str(exc)
    if not cfg.exists or not cfg.text.strip():
        return {}, ""
    try:
        if agent_id == "codex":
            doc = toml_load(cfg.text, str(cfg_path))
        else:
            doc = jsonc_load(cfg.text, str(cfg_path))
    except ConfigUnreadable as exc:
        return None, str(exc)
    if not isinstance(doc, dict):
        return None, f"{cfg_path} root is not an object"
    return doc, ""


def _status_row(agent_id: str, base_url: str, home: Path | str | None = None) -> dict[str, Any]:
    cfg_path = _config_path_for(agent_id, home=home)
    installed = _is_installed(agent_id, cfg_path, home=home)
    doc, err = _read_doc(agent_id, cfg_path)
    enabled = False
    if doc is not None and not err:
        container_key = "mcp_servers" if agent_id == "codex" else "mcpServers"
        servers = doc.get(container_key)
        if isinstance(servers, dict):
            enabled = _entry_points_at_base(agent_id, servers.get(SERVER_NAME), base_url)
    return {
        "agent_id": agent_id,
        "label": TARGET_LABELS[agent_id],
        "config_path": str(cfg_path),
        "installed": installed,
        "enabled": enabled,
        "error": err,
    }


def list_bus_mcp_targets(
    base_url: Optional[str] = None,
    home: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Inspect all 6 external client MCP configurations non-destructively."""
    norm_base = _normalize_base_url(base_url)
    return [_status_row(target_id, norm_base, home=home) for target_id in TARGETS]


def get_bus_mcp_target(
    agent_id: str,
    base_url: Optional[str] = None,
    home: Path | str | None = None,
) -> dict[str, Any]:
    """Inspect one external client's ``openprogram-sessions`` MCP configuration."""
    target_id = normalize_target_id(agent_id)
    return _status_row(target_id, _normalize_base_url(base_url), home=home)


def install_bus_mcp(
    agent_id: str,
    base_url: Optional[str] = None,
    home: Path | str | None = None,
) -> dict[str, Any]:
    """Atomically write/update ``openprogram-sessions`` in ``agent_id``'s MCP config."""
    target_id = normalize_target_id(agent_id)
    norm_base = _normalize_base_url(base_url)
    cfg_path = _config_path_for(target_id, home=home)
    token = _token_for_target(target_id)
    entry = _entry_for(target_id, norm_base, token)

    with _lock:
        cfg = ConfigText.read(cfg_path)
        if target_id == "codex":
            updated = toml_edit(
                cfg.text,
                deletes=[f"mcp_servers.{SERVER_NAME}"],
                table=f"mcp_servers.{SERVER_NAME}",
                table_values=entry,
                where=str(cfg_path),
            )
        else:
            doc = jsonc_load(cfg.text, str(cfg_path)) if cfg.text.strip() else {}
            if not isinstance(doc, dict):
                raise ConfigUnreadable(f"{cfg_path} root is not a JSON object")
            if "mcpServers" in doc and not isinstance(doc["mcpServers"], dict):
                raise ConfigUnreadable(f"{cfg_path}: mcpServers is not a JSON object")
            updated = jsonc_edit(
                cfg.text,
                sets={f"mcpServers.{SERVER_NAME}": entry},
                where=str(cfg_path),
            )
        if not cfg.exists or updated != cfg.text:
            cfg.write(updated)
    return _status_row(target_id, norm_base, home=home)


def uninstall_bus_mcp(
    agent_id: str,
    home: Path | str | None = None,
    base_url: Optional[str] = None,
) -> dict[str, Any]:
    """Atomically remove ONLY ``openprogram-sessions`` from ``agent_id``'s MCP config."""
    target_id = normalize_target_id(agent_id)
    norm_base = _normalize_base_url(base_url)
    cfg_path = _config_path_for(target_id, home=home)

    with _lock:
        cfg = ConfigText.read(cfg_path)
        if cfg.exists and cfg.text.strip():
            if target_id == "codex":
                doc = toml_load(cfg.text, str(cfg_path))
                present, _ = edit.get_path(doc, f"mcp_servers.{SERVER_NAME}")
                if present:
                    updated = toml_edit(
                        cfg.text,
                        deletes=[f"mcp_servers.{SERVER_NAME}"],
                        where=str(cfg_path),
                    )
                    if updated != cfg.text:
                        cfg.write(updated)
            else:
                doc = jsonc_load(cfg.text, str(cfg_path))
                if not isinstance(doc, dict):
                    raise ConfigUnreadable(f"{cfg_path} root is not a JSON object")
                present, _ = edit.get_path(doc, f"mcpServers.{SERVER_NAME}")
                if present:
                    updated = jsonc_edit(
                        cfg.text,
                        deletes=[f"mcpServers.{SERVER_NAME}"],
                        where=str(cfg_path),
                    )
                    if updated != cfg.text:
                        cfg.write(updated)
    return _status_row(target_id, norm_base, home=home)


__all__ = [
    "MCP_NAME",
    "SERVER_NAME",
    "STDIO_BRIDGE_MODULE",
    "TARGETS",
    "TARGET_LABELS",
    "get_bus_mcp_target",
    "install_bus_mcp",
    "list_bus_mcp_targets",
    "normalize_target_id",
    "sessions_mcp_url",
    "uninstall_bus_mcp",
]
