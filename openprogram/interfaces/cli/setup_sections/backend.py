"""Machines section.

A project is a folder on one machine, and its conversations run there:
this computer, or a machine commands run on. The machines themselves are
managed with ``openprogram machines``; this wizard step lists them and can
add one, asking for the settings its connection method declares.
"""
from __future__ import annotations

from openprogram.host._platform.language import said, tr


def _add_machine(text, choose) -> str | None:
    from openprogram.host.backend import SHELLS
    from openprogram.host.machines import kinds, new_machine_id, save_machine
    shells = [kind for kind in kinds.all_kinds() if kind.name in SHELLS and not kind.local_only]
    labels = {tr(kind.label, kind.label_zh or kind.label): kind for kind in shells}
    picked = choose(tr("How it is reached:", "怎样连接它："), list(labels), next(iter(labels), ""))
    if picked is None:
        return None
    kind = labels[picked]
    suggested = new_machine_id(kind.name)
    machine_id = text(tr("Machine id (lowercase, e.g. devbox):", "机器 ID（小写，如 devbox）："), default=suggested) or suggested
    connection: dict = {"kind": kind.name}
    required = set(kind.settings.get("required") or ())
    for key, spec in (kind.settings.get("properties") or {}).items():
        spec = spec if isinstance(spec, dict) else {}
        title = spec.get("title") or key
        title = tr(title, (spec.get("x-zh") or {}).get("title") or title)
        hint = "" if key in required else tr(" (blank = default)", "（留空使用默认值）")
        value = text(f"{title}{hint}" + tr(":", "："), default=str(spec.get("default") or "")) or ""
        if value:
            connection[key] = value
    return save_machine({"id": machine_id, "connection": connection}).id


def run_backend_section() -> int:
    from openprogram.host.machines import MachineError, list_environments
    from openprogram.interfaces.cli.setup_sections.prompts import _choose_key, _choose_one, _text

    names = tr(", ", "、").join(machine.id for machine in list_environments())
    print(tr(f"Machines a project can be on: {names}", f"项目可以在这些机器上：{names}"))
    picked = _choose_key(tr("Add a machine commands run on?", "要添加一台运行命令的机器吗？"),
                         {"done": tr("done", "完成"), "add": tr("+ add a machine", "+ 添加机器")}, "done")
    if picked is None:
        print(tr("Cancelled.", "已取消。"))
        return 1
    if picked == "add":
        try:
            added = _add_machine(_text, _choose_one)
        except MachineError as exc:
            print(tr("[error] ", "[错误] ") + said(exc))
            return 1
        if added is None:
            print(tr("Cancelled.", "已取消。"))
            return 1
        print(tr(f"Added machine: {added}. Open a folder on it to make a project there.",
                 f"已添加机器 {added}。打开它上面的一个文件夹，就能在那里建立项目。"))
    print(tr("Manage machines with `openprogram machines`.", "用 `openprogram machines` 管理机器。"))
    return 0
