"""``openprogram providers local-server <provider>`` — start a local server on demand."""
from __future__ import annotations

import sys
from typing import Optional

from openprogram.host._platform.language import read, tr


def cmd_local_server(provider: str, autostart: Optional[str], command: Optional[str]) -> int:
    from openprogram.models.providers.catalog.local import is_local_provider
    from openprogram.models.providers.settings import storage

    if not is_local_provider(provider):
        print(tr(f"{provider} is not a local provider; only a local server can be started on demand.",
                 f"{provider} 不是本地服务商；只有本地服务器可以按需启动。"),
              file=sys.stderr)
        return 2
    patch: dict = {}
    if autostart is not None:
        patch["server_autostart"] = autostart == "on"
    if command is not None:
        patch["server_command"] = command
    view = storage.set_provider_config(provider, patch) if patch else storage.get_provider_config(provider)
    if "error" in view:
        print(read(view, "error"), file=sys.stderr)
        return 1
    command_line = view.get("server_command") or view.get("server_default_command") or ""
    if isinstance(command_line, list):
        command_line = " ".join(command_line)
    autostart_on = bool(view.get("server_autostart"))
    print(tr(f"{provider}: autostart {'on' if autostart_on else 'off'}", f"{provider}：自动启动{'已打开' if autostart_on else '已关闭'}"))
    if command_line:
        source = "" if view.get("server_command") else tr(" (default)", "（默认）")
        print(tr("start command: ", "启动命令：") + f"{command_line}{source}")
    else:
        print(tr("start command: none set. Set one with --command, or the server cannot be started.",
                 "启动命令：未设置。请用 --command 设置，否则无法启动服务器。"))
    return 0
