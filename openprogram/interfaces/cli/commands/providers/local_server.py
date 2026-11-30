"""``openprogram providers local-server <provider>`` — start a local server on demand."""
from __future__ import annotations

import sys
from typing import Optional


def cmd_local_server(provider: str, autostart: Optional[str], command: Optional[str]) -> int:
    from openprogram.models.providers.catalog.local import is_local_provider
    from openprogram.models.providers.settings import storage

    if not is_local_provider(provider):
        print(f"{provider} is not a local provider; only a local server can be started on demand.",
              file=sys.stderr)
        return 2
    patch: dict = {}
    if autostart is not None:
        patch["server_autostart"] = autostart == "on"
    if command is not None:
        patch["server_command"] = command
    view = storage.set_provider_config(provider, patch) if patch else storage.get_provider_config(provider)
    if "error" in view:
        print(view["error"], file=sys.stderr)
        return 1
    command_line = view.get("server_command") or view.get("server_default_command") or ""
    if isinstance(command_line, list):
        command_line = " ".join(command_line)
    print(f"{provider}: autostart {'on' if view.get('server_autostart') else 'off'}")
    if command_line:
        source = "" if view.get("server_command") else " (default)"
        print(f"start command: {command_line}{source}")
    else:
        print("start command: none set. Set one with --command, or the server cannot be started.")
    return 0
