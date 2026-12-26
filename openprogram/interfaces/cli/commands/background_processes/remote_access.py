"""``openprogram remote-access <verb>`` CLI commands."""
from __future__ import annotations

import math
import time
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import terminal, worker_client
from openprogram.interfaces.cli.commands._output import emit_error, emit_json


def _offline_status() -> dict[str, Any]:
    from openprogram.host.security import remote_access as ways
    from openprogram.host.security import ways_in
    from openprogram.interfaces.server import lan_listener
    from openprogram.operations.worker.lifecycle import resolve_worker_port

    port = resolve_worker_port()
    return {
        "worker_running": False,
        "lan": {
            "on": lan_listener.configured(),
            "address": ways.lan_origin(port),
        },
        "anywhere": {
            "configured": ways.anywhere_configured(),
            **ways.anywhere.status(),
        },
        "own": ways_in.own_configured(),
    }


def _print_status(payload: dict[str, Any], *, as_json: bool) -> int:
    if as_json:
        emit_json(payload)
        return 0
    lan = payload.get("lan") or {}
    anyw = payload.get("anywhere") or {}

    def line(label: str, value: str) -> None:
        print(f"{terminal.fit(label, 17)} {value}")

    state, address = anyw.get("state") or ("configured" if anyw.get("configured") else "off"), anyw.get("address") or "-"
    line(tr("LAN (Same Wi-Fi):", "同一 Wi-Fi："),
         tr(f"{'on' if lan.get('on') else 'off'}  ({lan.get('address') or '-'})",
            f"{'开' if lan.get('on') else '关'}  （{lan.get('address') or '-'}）"))
    if lan.get("warning"):
        line(tr("LAN warning:", "同一 Wi-Fi 警告："), lan["warning"])
    line(tr("Anywhere:", "任何地方："), tr(f"state={state}  address={address}", f"状态：{state}  地址：{address}"))
    expires = anyw.get("expires")
    days = max(0, math.ceil((expires - time.time()) / 86400)) if expires else None
    if days is not None and days <= 14:
        print(tr(f"Anywhere stops in {days} day{'' if days == 1 else 's'}. Sign in again.", f"“任何地方”将在 {days} 天后停用，请重新登录。") if days
              else tr("Anywhere has stopped: the sign-in to Tailscale ran out. Sign in again.", "“任何地方”已停用：Tailscale 登录已过期，请重新登录。"))
    if anyw.get("login_url"):
        line(tr("Login URL:", "登录链接："), anyw["login_url"])
    if (anyw.get("on") or anyw.get("configured")) and not lan.get("on"):
        print(tr("Switch on Same Wi-Fi too, so your devices still work at home if Tailscale is unavailable: ",
                 "建议也打开“同一 Wi-Fi”：Tailscale 不可用时，你的设备在家里仍能连上：") + "openprogram remote-access set --lan on")
    if payload.get("own"):
        line(tr("Own address:", "自己的地址："), ", ".join(payload["own"]))
    if payload.get("worker_running") is False:
        print(tr("(Worker is not running; changes take effect on next worker start.)", "（Worker 未运行；更改在下次启动 Worker 时生效。）"))
    return 0


def _cmd_status(*, as_json: bool = False) -> int:
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint

    try:
        resolve_backend_endpoint()
    except OwnerAuthError:
        return _print_status(_offline_status(), as_json=as_json)

    from openprogram.interfaces.cli.commands.conversations.execution import _worker_request
    status_code, payload = _worker_request("GET", "/api/auth/remote-access")
    if status_code >= 400 or not isinstance(payload, dict):
        return emit_error(tr(f"Worker error ({status_code}): {payload}",
                             f"Worker 出错（{status_code}）：{worker_client.problem(payload, str(payload))}"), as_json=as_json)
    return _print_status({"worker_running": True, **payload}, as_json=as_json)


def _cmd_set(*, lan: str | None = None, anywhere: str | None = None, as_json: bool = False) -> int:
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint

    if lan is None and anywhere is None:
        return emit_error(tr("Pass at least one of --lan {on,off} or --anywhere {on,off}",
                             "请至少指定 --lan {on,off} 和 --anywhere {on,off} 中的一项"), as_json=as_json, code=2)

    body: dict[str, bool] = {}
    if lan is not None:
        body["lan"] = (lan == "on")
    if anywhere is not None:
        body["anywhere"] = (anywhere == "on")

    try:
        resolve_backend_endpoint()
    except OwnerAuthError:
        from openprogram.host.security import remote_access as ways
        from openprogram.interfaces.server import lan_listener
        if "lan" in body:
            lan_listener.remember(body["lan"])
        if "anywhere" in body:
            ways.set_anywhere_configured(body["anywhere"])
        return _print_status(_offline_status(), as_json=as_json)

    from openprogram.interfaces.cli.commands.conversations.execution import _worker_request
    status_code, payload = _worker_request("PUT", "/api/auth/remote-access", body)
    if status_code >= 400 or not isinstance(payload, dict):
        detail = payload.get("detail") if isinstance(payload, dict) else payload
        return emit_error(tr(f"Worker refused update ({status_code}): {detail}",
                             f"Worker 拒绝了更改（{status_code}）：{worker_client.problem(payload, str(detail))}"), as_json=as_json)
    return _print_status({"worker_running": True, **payload}, as_json=as_json)


def dispatch_remote_access(args, parser) -> int:
    verb = getattr(args, "remote_access_verb", None)
    as_json = bool(getattr(args, "json", False))
    if verb == "status":
        return _cmd_status(as_json=as_json)
    if verb == "set":
        return _cmd_set(
            lan=getattr(args, "lan", None),
            anywhere=getattr(args, "anywhere", None),
            as_json=as_json,
        )
    parser.print_commands()
    return 2
