"""``openprogram providers add-custom`` and ``openprogram providers config`` CLI handlers."""
from __future__ import annotations

import sys
from typing import Optional

from openprogram.host._platform.language import read, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json


def cmd_add_custom(
    label: str,
    *,
    base_url: str,
    provider_id: str = "",
    local: bool = False,
    api: str = "openai-completions",
    as_json: bool = False,
) -> int:
    from openprogram.models.providers.settings import storage

    res = storage.create_custom_provider(
        provider_id or "",
        label,
        base_url,
        local=local,
        api=api,
    )
    if not res.get("ok"):
        return emit_error(
            str(read(res, "error") or tr("Failed to create custom provider", "创建自定义服务商失败")),
            as_json=as_json,
        )
    if as_json:
        emit_json(res)
    else:
        print(
            tr(
                f"Created custom provider {res['id']} ({res['api']}) -> {res['base_url']}",
                f"已创建自定义服务商 {res['id']}（{res['api']}）-> {res['base_url']}",
            )
        )
    return 0


def cmd_provider_config(
    provider: str,
    *,
    base_url: Optional[str] = None,
    clear_base_url: bool = False,
    as_json: bool = False,
) -> int:
    from openprogram.models.providers.settings import storage

    patch: dict = {}
    if clear_base_url:
        patch["base_url"] = ""
    elif base_url is not None:
        patch["base_url"] = base_url

    view = storage.set_provider_config(provider, patch) if patch else storage.get_provider_config(provider)
    if "error" in view:
        return emit_error(str(read(view, "error")), as_json=as_json)
    if as_json:
        emit_json({"provider": provider, **view})
        return 0
    resolved = storage._resolve_base_url(provider) or ""
    print(f"{provider}:")
    print(tr("  api: ", "  协议：") + str(view.get("api") or "openai-completions"))
    print(
        tr("  base_url: ", "  接口地址：")
        + (view.get("base_url") or tr(f"(default: {resolved})", f"（默认：{resolved}）"))
    )
    if "server_autostart" in view:
        state = tr("on", "已开启") if view["server_autostart"] else tr("off", "已关闭")
        print(tr("  server_autostart: ", "  按需启动：") + state)
    return 0
