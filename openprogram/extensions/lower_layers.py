"""What the extensions hand down to the runtime and models when they load.

``openprogram.runtime`` and ``openprogram.models`` sit below the extensions
and never import them. What they need from them arrives through ports they
own, filled in here:

* ``runtime.extension_link`` — the skills a prompt lists (their loader and
  the ``<available_skills>`` renderer);
* ``runtime.commands.registry`` — the plugin and skill command sources,
  re-snapshotted on every reload. MCP servers push their prompts with
  ``sync_mcp_prompts`` when they connect (``mcp.registry``);
* ``models.gateway.mcp_port`` — the MCP servers the gateway lends and gives
  Claude Desktop: those turned on, their token files, which sign in with
  OAuth over streamable HTTP and which carry a bearer token; and the tools
  of the servers connected now, and a call of one, which the gateway's MCP
  hub hands on to the agents.

Each provider imports its extension module when it is called, never here,
so loading this module stays cheap and a test that replaces
``skills.loader.offered_skills`` is what the runtime sees.
"""
from __future__ import annotations


class _Skills:
    """The skills source of ``runtime.extension_link``."""

    def list_skills(self, project=None, *, lists=None):
        from openprogram.extensions.skills import loader
        from openprogram.runtime.agent_registry.gating import gate

        lists = lists if isinstance(lists, dict) else getattr(lists, "__dict__", {})
        names = {key: lists.get(key) or () for key in ("disabled", "allowed", "categories")}
        return [s for s in loader.offered_skills(project)
                if gate(name=s.name, category=s.category or "", **names) is None]

    def load_skills(self, dirs):
        from openprogram.extensions.skills import loader

        return loader.load_skills(dirs)

    def format_skills_for_prompt(self, skills):
        from openprogram.extensions.skills import loader

        return loader.format_skills_for_prompt(skills)


def _sync_plugin_commands() -> None:
    from openprogram.extensions.plugins import commands

    commands.sync_into_registry()


def _sync_skill_commands() -> None:
    from openprogram.extensions.skills import commands

    commands.sync_into_registry()


def _project_skill_commands(project):
    from openprogram.extensions.skills import commands

    return commands.project_commands(project)


def _mcp_servers():
    from openprogram.extensions.mcp import config

    # Another agent works for no project of OpenProgram's: a project's own server is not for it.
    return [server for server in config.load_configs() if not server.projects]


def _mcp_token_storage(name: str):
    from openprogram.extensions.mcp import token_storage

    return token_storage.FileTokenStorage(name)


def _mcp_oauth_over_http(cfg) -> bool:
    from openprogram.extensions.mcp import config

    return getattr(cfg, "type", "") == config.HTTP and getattr(cfg, "auth_kind", "") == config.AUTH_OAUTH


def _mcp_bearer_token(cfg) -> str:
    from openprogram.extensions.mcp import config

    if getattr(cfg, "auth_kind", "") != config.AUTH_BEARER:
        return ""
    return getattr(cfg, "bearer_token", None) or ""


def _mcp_hub_servers():
    from openprogram.extensions.mcp import registry
    from openprogram.extensions.mcp.client import available

    out = []
    for client in registry.list_clients():
        cfg = client.config
        if not available(client) or not getattr(cfg, "enabled", True) or getattr(cfg, "projects", None):
            continue
        out.append({
            "name": cfg.name,
            "url": getattr(cfg, "url", "") or "",
            "title": str(getattr(client, "title", "") or ""),
            "about": str(getattr(cfg, "description", "") or ""),
            "timeout": float(getattr(cfg, "timeout_seconds", 0) or 0),
            "tools": [tool.model_dump(by_alias=True, exclude_none=True, mode="json") for tool in client.tools],
        })
    return out


def _mcp_tool_name(server: str, tool: str) -> str:
    from openprogram.extensions.mcp.adapter import namespace_tool_name

    return namespace_tool_name(server, tool)


async def _mcp_call_tool(server: str, tool: str, arguments):
    from openprogram.extensions.mcp import registry

    client = registry.get_client(server)
    if client is None or not registry.available(client) or getattr(client.config, "projects", None):
        raise LookupError(f"OpenProgram isn't connected to an MCP server called {server}")
    result = await client.call_tool(tool, arguments or {})
    return result.model_dump(by_alias=True, exclude_none=True, mode="json")


def register() -> None:
    from openprogram.models.gateway.mcp import port as mcp_port
    from openprogram.runtime import extension_link
    from openprogram.runtime.commands import registry as command_registry

    extension_link.register_skills(_Skills())
    command_registry.register_source("plugin", _sync_plugin_commands)
    command_registry.register_source("skill", _sync_skill_commands, for_project=_project_skill_commands)
    mcp_port.register(
        servers=_mcp_servers,
        token_storage=_mcp_token_storage,
        oauth_over_http=_mcp_oauth_over_http,
        bearer_token=_mcp_bearer_token,
        hub_servers=_mcp_hub_servers,
        call_tool=_mcp_call_tool,
        tool_name=_mcp_tool_name,
    )


__all__ = ["register"]
