"""Language-server clients for agent tools.

Language servers answer questions a grep cannot: which call sites are
real, where a symbol is actually defined, and what the type checker
thinks of the file the agent just edited — against the working tree as
it stands, not a pre-built index.

One server per language per workspace, started on first use, cached for
the life of the process, shut down at exit. A missing server binary is
reported as ``unavailable``; the tools stay registered so the model
learns installing it is possible.
"""
from .client import (
    LanguageServer,
    ServerSpec,
    ServerUnavailable,
    ensure_server_warming,
    find_workspace,
    get_server,
    get_warm_diagnostics,
    list_server_specs,
    prewarm_workspace,
    register_server_spec,
    shutdown_all,
    shutdown_idle_servers,
    sync_warm_file,
    unregister_server_spec,
    wait_for_warming_server,
)

__all__ = [
    "LanguageServer",
    "ServerSpec",
    "ServerUnavailable",
    "ensure_server_warming",
    "find_workspace",
    "get_server",
    "get_warm_diagnostics",
    "list_server_specs",
    "prewarm_workspace",
    "register_server_spec",
    "shutdown_all",
    "shutdown_idle_servers",
    "sync_warm_file",
    "unregister_server_spec",
    "wait_for_warming_server",
]
