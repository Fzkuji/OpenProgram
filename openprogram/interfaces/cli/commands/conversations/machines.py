"""``openprogram machines`` — the computers OpenProgram reaches.

A machine has one connection: how it is reached. Its kind is the
connection method (ssh, wsl, docker, osworld, ...). This command names no
method: ``add`` takes the method followed by ``KEY=VALUE`` settings, and
the method's own schema checks them.
"""
from __future__ import annotations

import json
import logging
import sys

from openprogram.host._platform.language import read, said, tr
from openprogram.interfaces.cli import terminal

_log = logging.getLogger(__name__)


def _load_kinds() -> None:
    """Make the methods registered above the host known (osworld): they register when Programs load."""
    try:
        import openprogram.programs  # noqa: F401
    except Exception:
        # Programs are optional here: without them only the host's own methods are listed.
        _log.debug("Programs did not load; their machine methods are not known", exc_info=True)


_SYSTEMS = {"darwin": "macOS", "macos": "macOS", "mac": "macOS", "windows": "Windows", "linux": "Linux"}
#: The mark of each state, and its words.
_STATES = {"connected": ("done", ("connected", "已连接")), "connecting": ("working", ("connecting", "正在连接")),
           "disconnected": ("idle", ("switched off", "已关闭")), "error": ("failed", ("not connected", "未连接"))}


def _name(machine) -> str:
    return tr(machine.name, "这台电脑") if machine.is_local else machine.name


def _screen() -> None:
    """The machines for a person: their state as the running OpenProgram sees it."""
    from openprogram.host import machines
    from openprogram.interfaces.cli.commands.conversations.overview import Source

    source = Source("state", "all", 0)
    source.read()
    known = {machine["id"]: machine for machine in source.data.get("machines") or []} if source.live else {}
    running: dict[str, int] = {}
    for section in source.data["sections"] if source.live else []:
        for row in section["rows"]:
            running[row["machine_id"]] = running.get(row["machine_id"], 0) + (row["state"] == "working")
    pen, listed = terminal.style(sys.stdout), machines.list_machines() + machines.discovered_machines()
    names = max([13, *(terminal.cells(_name(machine)) for machine in listed)])
    ids = max(terminal.cells(machine.id) for machine in listed)
    for machine in listed:
        state = known.get(machine.id) or {}
        mark, pair = (_STATES["disconnected"] if not machine.enabled
                      else _STATES.get(state.get("state"), ("idle", ("not checked", "未检查"))))
        words = tr(*pair)
        system = str(machine.system or "")
        busy = running.get(machine.id, 0)
        about = tr(f"{busy} running", f"{busy} 个正在运行") if busy else "" if machine.is_local else words
        if state.get("message") and mark == "failed":
            about = words + tr(": ", "：") + read(state, "message")
        line = (f"{pen.fit(_name(machine), min(names, 24))}  {pen.dim(pen.fit(machine.id, min(ids, 20)))}  "
                f"{pen.dim(pen.fit(_SYSTEMS.get(system.lower(), system), 8))}")
        room = max(10, pen.width - min(names, 24) - min(ids, 20) - 16)
        print(f"{pen.mark('done' if machine.is_local else mark)} {line}  {terminal.clip(about, room, pen.ellipsis)}".rstrip())
    if not source.live and len(listed) > 1:
        unchecked = tr("OpenProgram is not running, so the connections are not checked.", "OpenProgram 未运行，因此没有检查连接。")
        print(f"\n{pen.dim(unchecked)}\n{pen.hint('openprogram restart')}")


def _print_list(show_kinds: bool) -> int:
    from openprogram.host import machines

    if terminal.is_tty(sys.stdout) and not show_kinds:
        _screen()
        return 0
    fit = terminal.fit
    print(f"{'id':16} {fit(tr('state', '状态'), 5)} {fit(tr('name', '名称'), 20)} {tr('connection', '连接')}")
    for machine in machines.list_machines() + machines.discovered_machines():
        state = tr("on", "开") if machine.enabled else tr("off", "关")
        name = _name(machine)[:20]
        reached = tr(machine.describe(), "这台电脑") if machine.is_local else machine.describe()
        print(f"{machine.id:16} {fit(state, 5)} {name}{' ' * (20 - terminal.cells(name))} {reached}")
    if show_kinds:
        print(tr("\nConnection methods:", "\n连接方式："))
        for kind in machines.kinds.all_kinds():
            if kind.local_only or kind.paired:
                continue
            properties = kind.settings.get("properties") or {}
            required = set(kind.settings.get("required") or ())
            fields = ", ".join(
                f"{key}{'' if key in required else '?'}" + (tr(" (secret)", "（保密）") if spec.get("secret") else "")
                for key, spec in properties.items() if isinstance(spec, dict))
            print(f"  {kind.name:14} {tr(kind.label, kind.label_zh or kind.label)}" + (tr(": ", "：") + fields if fields else ""))
    return 0


def _value(raw: str, spec: dict):
    """A setting typed as its schema says; a string otherwise."""
    wanted = spec.get("type") if isinstance(spec, dict) else None
    if wanted in ("integer", "number", "boolean", "array", "object"):
        try:
            return json.loads(raw)
        except ValueError:
            return raw
    return raw


def connection_from_args(words: list[str] | None) -> dict:
    """The connection object ``add`` builds: the method, then ``KEY=VALUE`` settings."""
    from openprogram.host.machines import MachineError, kinds
    if not words:
        raise MachineError("name how the machine is reached: METHOD, then its KEY=VALUE settings",
                           zh="请指定连接方式：先写 METHOD，再写它的 KEY=VALUE 设置")
    kind_name, settings = words[0].strip().lower(), words[1:]
    stored: dict = {"kind": kind_name}
    kind = kinds.get(kind_name)
    properties = (kind.settings.get("properties") or {}) if kind is not None else {}
    for item in settings:
        key, sep, raw = item.partition("=")
        if not sep or not key.strip():
            raise MachineError(f"settings are KEY=VALUE, not {item!r}", zh=f"设置的格式是 KEY=VALUE，不能是 {item!r}")
        stored[key.strip()] = _value(raw, properties.get(key.strip()) or {})
    return stored


def dispatch(args) -> int:
    from openprogram.host.machines import (
        MachineError,
        delete_machine,
        get_machine,
        peer,
        save_machine,
        set_enabled,
    )
    _load_kinds()
    verb = getattr(args, "machines_verb", None)
    if verb in (None, "list"):
        return _print_list(bool(getattr(args, "kinds", False)))
    try:
        if verb == "add":
            payload = {"id": args.id, "name": args.name, "connection": connection_from_args(args.connection)}
            machine = save_machine(payload)
            print(tr(f"Saved machine {machine.id!r}: {machine.describe()}", f"已保存机器 {machine.id!r}：{machine.describe()}"))
            return 0
        if verb in ("remove", "enable", "disable", "test") and get_machine(args.id) is None:
            print(tr(f"[error] unknown machine {args.id!r}", f"[错误] 没有机器 {args.id!r}"))
            return 1
        if verb == "remove":
            # This process exits next: the containers go before it does, not in a thread it would cut off.
            machine = get_machine(args.id)
            left = not peer.is_paired(machine) or peer.leave(machine)
            delete_machine(args.id, wait=True)
            if not left:
                print(tr(f"Could not check whether {machine.name} still lists this computer.",
                         f"无法确认 {machine.name} 的设备列表中是否还有这台电脑。"))
            print(tr(f"Removed {args.id!r}. Projects on it stop running until it is added back.",
                     f"已移除 {args.id!r}。重新添加之前，它上面的项目不能运行。"))
            return 0
        if verb in ("enable", "disable"):
            set_enabled(args.id, verb == "enable", wait=True)
            print(tr(f"Machine {args.id!r} is {'on' if verb == 'enable' else 'off'}.",
                     f"机器 {args.id!r} 已{'开启' if verb == 'enable' else '关闭'}。"))
            return 0
        if verb == "test":
            from openprogram.host.machines.check import check_machine
            ok, message = check_machine(get_machine(args.id))
            print((tr("ok: ", "正常：") if ok else tr("failed: ", "失败：")) + said(message))
            return 0 if ok else 1
    except MachineError as exc:
        print(tr("[error] ", "[错误] ") + said(exc))
        return 1
    print(tr(f"[error] unknown verb {verb!r}", f"[错误] 没有子命令 {verb!r}"))
    return 2
