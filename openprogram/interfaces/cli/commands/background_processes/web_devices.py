"""``openprogram web pair`` and ``openprogram web devices``.

Pairing signs another device (a phone, a second computer's browser) in to
this profile's Web server for good: the printed link carries a single-use
code in its fragment, valid ten minutes. The worker mints and checks the
codes (``interfaces/server/device_access.py``); this module only asks it.

A device that pairs is one of my devices (``host/my_devices``) unless the code
is for this computer only, and revoking one of them removes it from all.
"""
from __future__ import annotations

import json
import sys
import time

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli import terminal, worker_client
from openprogram.host._platform.terminal import print_qr

_NO_REMOTE_ORIGIN = ("""\
This Web server only listens on this computer, so another device cannot open it.
Make it reachable first, then pair again:
  - same Wi-Fi: switch on Settings → Devices → Same Wi-Fi
    (or  openprogram remote-access set --lan on)
  - from anywhere: switch on Settings → Devices → Anywhere
    (or  openprogram remote-access set --anywhere on)
  - an https address of your own: add it under Settings → Devices → Own address
    (or to web.allowed_origins; it applies within a minute)
  - custom bind or VPN: set both web.host (e.g. 0.0.0.0) and web.allowed_origins,
    then run  openprogram worker restart
Or pass --base-url with an Origin the server already accepts.""", """\
这个 Web 服务器只监听这台电脑，其他设备无法打开它。
请先让它可以访问，然后重新配对：
  - 同一 Wi-Fi：打开“设置 → 设备 → 同一 Wi-Fi”
    （或运行  openprogram remote-access set --lan on）
  - 从任何地方访问：打开“设置 → 设备 → 任何地方”
    （或运行  openprogram remote-access set --anywhere on）
  - 自己的 https 地址：在“设置 → 设备 → 自己的地址”中添加
    （或写入 web.allowed_origins，一分钟内生效）
  - 自定义监听地址或 VPN：同时设置 web.host（例如 0.0.0.0）和 web.allowed_origins，
    然后运行  openprogram worker restart
也可以用 --base-url 指定服务器已经接受的 Origin。""")


def _what_it_opens(mine: bool) -> str:
    """What the device that uses the code can do, as Settings → Devices says it."""
    from openprogram.host.my_devices import rules, store
    from openprogram.state.paths import get_active_profile

    if not mine:
        return tr("Whoever uses it can run commands on this computer, and through it could reach your other devices. "
                  "Only for someone you trust completely.",
                  "使用它的人能在这台电脑上运行命令，也可能由此进入你的其他设备。只给完全信任的人。")
    if str(get_active_profile() or "").lower() == "dev":  # It keeps no list.
        return tr("It will have full access to this computer.", "它可以完全使用这台电脑。")
    state, cards = store.load(), store.cards()
    inside = sorted(rules.devices_in(state), key=lambda key: key != state.me)
    names = [cards[key]["name"] for key in inside if cards.get(key, {}).get("name")]
    return tr(f"It will have full access to all your devices: {', '.join(names)}.",
              f"它可以完全使用你的所有设备：{'、'.join(names)}。") if len(names) > 1 else tr(
        "It will have full access to this computer and to every device you add later.",
        "它可以完全使用这台电脑，以及你以后添加的所有设备。")


def cmd_web_pair(base_url: str | None, label: str | None, *, mine: bool = True) -> int:
    from openprogram.host.security.backend_endpoint import (
        OwnerAuthError,
        canonicalize_origin,
        read_active_web_access,
    )

    endpoint = worker_client.require_backend_endpoint()
    body = {"mine": mine, **({"label": label} if label else {})}
    status, payload = worker_client.request(endpoint, "POST", "/api/auth/pairings", body)
    if status != 200 or not isinstance(payload, dict):
        print(tr(f"error: the worker refused to create a pairing ({status})", f"错误：Worker 拒绝创建配对（{status}）"), file=sys.stderr)
        return 1
    origins = payload.get("origins") or []
    links = payload.get("links") or {}
    if base_url:
        try:
            origin = canonicalize_origin(base_url)
        except OwnerAuthError as exc:
            print(tr("error: ", "错误：") + said(exc), file=sys.stderr)
            return 1
        if origin not in origins:
            try:
                effective = read_active_web_access().effective_origins
            except OwnerAuthError:
                effective = frozenset()
            if origin not in effective:
                print(tr(f"error: {origin} is not an Origin this Web server accepts",
                         f"错误：这个 Web 服务器不接受 Origin {origin}"), file=sys.stderr)
                return 1
    elif origins:
        origin = origins[0]
    else:
        print(tr(*_NO_REMOTE_ORIGIN), file=sys.stderr)
        return 1

    url = links.get(origin) if isinstance(links, dict) and isinstance(links.get(origin), str) else ""
    if not url:
        url = f"{origin}/#pair={payload['code']}"
    minutes = max(1, round((float(payload["expires_at"]) - time.time()) / 60))
    print(tr("Scan with the other device's camera, or open the link there.", "用另一台设备的相机扫描，或在那台设备上打开链接。"))
    print()
    print_qr(url)
    print(url)
    print()
    print(_what_it_opens(mine))
    print(tr(f"Works once, for {minutes} minutes. Treat it like a password.", f"只能使用一次，{minutes} 分钟内有效。请像密码一样保管。"))
    print(tr("Paired devices stay signed in; see or revoke them with `openprogram web devices`.",
             "已配对的设备会保持登录；用 `openprogram web devices` 查看或撤销。"))
    for warning in payload.get("warnings") or ():
        if isinstance(warning, str) and warning.strip():
            print(tr(f"warning: {warning}", f"警告：{warning}"), file=sys.stderr)
    return 0


def _ago(timestamp: float) -> str:
    seconds = max(0, int(time.time() - float(timestamp)))
    if seconds < 90:
        return tr("just now", "刚刚")
    unit, chinese, size = next(row for row in (("day", "天", 86400), ("hour", "小时", 3600), ("minute", "分钟", 60)) if seconds >= row[2])
    count = seconds // size
    return tr(f"{count} {unit}{'s' if count != 1 else ''} ago", f"{count} {chinese}前")


def _lines(devices: list[dict]) -> list[list[dict]]:
    """The entries of each device, the last used first: one device may hold several, as in Settings → Devices."""
    lines: dict[tuple, list[dict]] = {}
    for device in sorted(devices, key=lambda d: d["last_used_at"], reverse=True):
        member = device.get("member")
        lines.setdefault((member, device.get("profile")) if member else (device["id"],), []).append(device)
    return list(lines.values())


def cmd_web_devices(verb: str | None, device_id: str | None, *, as_json: bool) -> int:
    endpoint = worker_client.require_backend_endpoint()
    if verb == "revoke":
        status, payload = worker_client.request(endpoint, "GET", "/api/auth/devices")
        listed = (payload.get("devices") or []) if status == 200 and isinstance(payload, dict) else []
        line = next((line for line in _lines(listed) if any(d["id"] == device_id for d in line)), [])
        # Of one of my devices the first removes it from all of them, with its other entries here.
        answers = [worker_client.request(endpoint, "DELETE", f"/api/auth/devices/{one}")
                   for one in [*(entry["id"] for entry in line if entry["id"] != device_id), device_id]]
        status = next((status for status, _payload in answers if status not in (204, 404)), 0) or min(
            status for status, _payload in answers)
        if status == 204:
            everywhere = any(entry.get("mine") for entry in line)
            print(tr(f"Revoked {device_id}." + (" It is removed from all your devices." if everywhere else ""),
                     f"已撤销 {device_id}。" + ("它已从你的所有设备中移除。" if everywhere else "")))
            return 0
        if status == 409:
            print(tr("error: the list of your devices is full. Use Settings → Devices → Start again from this computer.",
                     "错误：设备列表已满。请使用“设置 → 设备 → 从这台电脑重新开始”。"), file=sys.stderr)
            return 1
        if status == 404:
            print(tr(f"error: no paired device {device_id}", f"错误：没有已配对的设备 {device_id}"), file=sys.stderr)
            return 1
        print(tr(f"error: the worker refused ({status})", f"错误：Worker 拒绝了请求（{status}）"), file=sys.stderr)
        return 1

    status, payload = worker_client.request(endpoint, "GET", "/api/auth/devices")
    if status != 200 or not isinstance(payload, dict):
        print(tr(f"error: the worker refused ({status})", f"错误：Worker 拒绝了请求（{status}）"), file=sys.stderr)
        return 1
    devices = payload.get("devices") or []
    if as_json:
        print(json.dumps(devices, indent=2))
        return 0
    if not devices:
        print(tr("No paired devices. Pair one with `openprogram web pair`.", "没有已配对的设备。配对一台：`openprogram web pair`。"))
        return 0
    devices = [line[0] for line in _lines(devices)]
    width = max(5, max(terminal.cells(d["label"]) for d in devices))
    print(f"{'ID':<16}  {terminal.fit(tr('NAME', '名称'), width)}  {tr('LAST USED', '最近使用')}")
    for device in devices:
        print(f"{device['id']:<16}  {terminal.fit(device['label'], width)}  {_ago(device['last_used_at'])}")
    return 0
