"""Claude Code in a WSL distro: its ``~/.claude/settings.json`` there wired
like this machine's, for the gateway as the distro reaches it.

After yetone/magpie ``internal/agent/wsl.go`` (``wslKinds``' claude,
``wslAgent``, ``asleep``) with ``claude.go``'s ``claudeIn`` at a distro's
place (MIT License, Copyright (c) yetone). On Windows each running distro
whose probe finds ``~/.claude`` or a ``claude`` of its own is a row,
``claude_code@wsl:<distro>``, written as the ``claude_code`` row is
(``claude_code._wire_at``) through ``\\\\wsl.localhost``: the gateway's
address is OpenProgram's own while the distro's 127.0.0.1 is Windows',
else Windows' address on the WSL network (``wsl.Distro.base``), and the file,
which holds the key, is made the owner's alone from inside the distro. Its
requests are Claude Code's (the row sends Claude Code's key). Under NAT a
connected row asks from inside the distro whether the gateway answers there
(``wsl.check``, magpie ``unreachable``): one shut says Windows' firewall
keeps WSL out, and starts the search for another of Windows' addresses
that answers (``wsl_net.find_via``), which it is then written again to reach.

Through ``\\\\wsl.localhost`` Windows can't follow a link the distro has,
so where ``~/.claude`` or ``~/.claude.json`` leads elsewhere (to
``/mnt/c/Users/me/.claude``, say), the file is opened where the distro's
``readlink -f`` says it leads (``wsl.Distro.open``, magpie ``place.join``
with ``claudeDir`` and ``claudeGlobal``); a link the distro couldn't resolve
is written through by nothing.

A connected distro that stopped keeps its row, as last seen: it is never
started to be written, its model list is written on the round after it
runs again, and disconnecting it leaves its files as they are.

Claude Desktop's Code tab on Windows runs Claude Code in a distro too, on
that file: while Desktop is on the gateway each running distro's is told
Desktop's models (``claude_desktop.code_paths``), connected or not.
"""
from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import tr

from . import wsl
from .base import Agent, Wiring, Write

PREFIX = "claude_code@wsl:"
NAME = "Claude Code"

wsl.want(dirs=(".claude",), bins=("claude",))


def _noted() -> dict[str, wsl.Distro]:
    """The distros of connected rows, as noted when they were wired."""
    from .. import stash
    found: dict[str, wsl.Distro] = {}
    try:
        records = stash.connected()
    except stash.StashUnreadable:
        return found
    for agent_id, record in records.items():
        if not agent_id.startswith(PREFIX):
            continue
        data = (record or {}).get("distro") or {}
        try:
            distro = wsl.Distro(**{k: v for k, v in data.items() if k in wsl.Distro.__dataclass_fields__})
        except TypeError:
            continue
        if distro.name:
            distro.running = False
            found[distro.name] = distro
    return found


def agent_in(distro: wsl.Distro, live: bool = True) -> Agent:
    """The row of ``distro``'s Claude Code; ``live`` False for a stopped
    distro's, shown and turned off without starting it."""
    from . import claude_code as cc
    from .engine import AgentConfigError
    agent_id = PREFIX + distro.name

    def folder() -> Path:
        # where ~/.claude leads when it is a link (magpie claudeDir at a
        # distro's place)
        return distro.join(".claude")

    def settings() -> Path:
        return folder() / "settings.json"

    def global_file() -> Path:
        # its .config.json when there is one, else ~/.claude.json where that
        # leads (magpie claudeGlobal at a distro's place)
        legacy = folder() / ".config.json"
        try:
            if legacy.is_file() and legacy.stat().st_size > 0:
                return legacy
        except OSError:
            pass
        return distro.join(".claude.json")

    inner = cc._wire_at(settings, reach=distro.base, global_at=global_file)

    def wire(at: Wiring) -> list[Write]:
        if not live:
            raise AgentConfigError(f"WSL {distro.name} isn't running; start it to change its {NAME}",
                                   zh=f"WSL {distro.name} 没有运行；请先启动它，再更改其中的 {NAME}")
        distro.require_reach(".claude", "settings.json")
        distro.require_reach(".claude.json")
        at.record["distro"] = asdict(distro)
        return inner(at)

    def unwire(record: dict[str, Any]) -> None:
        if live:
            cc._unonboard(record)
            return
        from .. import stash
        for path in list((record.get("files") or {})):
            stash.forget_file(agent_id, path)

    def notice() -> str:
        if not distro.mirrored():
            from ..address import worker_base_url
            return wsl.not_mirrored(distro, NAME, distro.base(worker_base_url()))
        if distro.no_relay():
            return tr(f"WSL {distro.name} is in {distro.net} networking with localhostForwarding=false in "
                      f"%UserProfile%\\.wslconfig, so 127.0.0.1 there isn't relayed to Windows, where OpenProgram "
                      "listens. Remove localhostForwarding=false under [wsl2] and run wsl --shutdown.",
                      f"WSL {distro.name} 使用 {distro.net} 网络，并在 %UserProfile%\\.wslconfig 中设置了 localhostForwarding=false，"
                      "因此其中的 127.0.0.1 不会转发到 OpenProgram 所在的 Windows。"
                      "请删除 [wsl2] 下的 localhostForwarding=false，然后运行 wsl --shutdown。")
        return ""

    def check() -> str:
        if not live:
            return ""
        from ..address import worker_base_url
        return wsl.check(distro, f"{NAME} · WSL {distro.name}", worker_base_url())

    # effort and permission mode as on this computer; the status line runs
    # a Windows program, so a distro's Claude Code has none of OpenProgram's
    choices = cc.Choices(agent_id, settings, here=False, reachable=lambda: live)
    return Agent(
        id=agent_id, name=f"{NAME} · WSL {distro.name}", icon="anthropic", kind="cli", protocol="anthropic",
        dir=folder, path=settings, fields=cc._fields(choices), key_of="claude_code",
        apply_kept=choices.apply, read_back=choices.read_back,
        wire=wire, unwire=unwire, after=cc._after_at(agent_id, settings, chmod=distro.chmod if live else None,
                                                     choices=choices),
        notice=notice, check=check, detect=lambda: True, detect_only=True, loose=cc.OWN_LOOSE,
        # reading a stopped distro's file would start the distro
        sign_in="Claude", wired=lambda: False,
    )


def agents() -> list[Agent]:
    """The rows of the running distros with Claude Code, and of connected
    ones stopped since (none off Windows)."""
    if not wsl.on():
        return []
    now = wsl.running()
    rows = [agent_in(distro) for distro in now.values() if distro.found(".claude", "claude")]
    for name, distro in _noted().items():
        if name not in now:
            rows.append(agent_in(distro, live=False))
    return rows

