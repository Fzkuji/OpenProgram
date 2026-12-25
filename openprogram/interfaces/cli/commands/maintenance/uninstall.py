"""``openprogram uninstall``: asks whether to keep the data, and keeps it unless told otherwise."""
from __future__ import annotations

import os
import sys

from openprogram.host._platform.language import tr


def _count(folder) -> int:
    try:
        return sum(1 for entry in os.scandir(folder) if not entry.name.startswith("."))
    except OSError:
        return 0


def _what_is_in(found) -> str:
    """What deleting the data takes away, in words."""
    conversations = _count(found.state / "conversations")
    held = [tr(f"{conversations} conversation{'s' * (conversations != 1)} with {'their' if conversations != 1 else 'its'} files",
               f"{conversations} 个对话及其文件"),
            tr("Memory", "记忆"), tr("settings", "设置"),
            tr("sign-ins and keys", "登录信息和密钥"), tr("installed programs", "已安装的程序"), tr("the backups in it", "其中的备份")]
    worktrees = _count(found.state / "worktrees")
    if worktrees:
        held.append(tr(f"{worktrees} Git worktree{'s' * (worktrees != 1)} of agents with changes that may be nowhere else",
                       f"{worktrees} 个 Agent 的 Git worktree，其中的更改可能没有保存在别处"))
    return tr(", ", "、").join(held)


def _ask(question: str) -> str:
    return input(question).strip().lower()


def cmd_uninstall(args) -> int:
    from openprogram.host._platform.keychain import explicit_act
    from openprogram.interfaces.cli import terminal
    from openprogram.operations.storage import uninstall

    found = uninstall.look()
    asks = terminal.is_tty(sys.stdin)
    if not asks and not args.yes:
        print(tr("Nothing was removed. Add --yes to uninstall without being asked; the data is kept unless "
                 "--remove-data is given too.",
                 "没有移除任何内容。加 --yes 可以不经询问直接卸载；除非同时加 --remove-data，否则会保留数据。"), file=sys.stderr)
        return 2
    if found.app_open:
        print(tr("The OpenProgram App is open. Quit it, then run this again.",
                 "OpenProgram App 正在运行。请退出它，然后重新运行此命令。"), file=sys.stderr)
        return 1
    name = tr(f"the profile {found.profile}", f"配置档 {found.profile}") if found.profile else "OpenProgram"
    command, store = found.command, found.store if found.store and not found.apps else None
    print(tr(f"This removes {name} from this computer: its background service and start at login"
             + (f", the command {command}" if command else "")
             + (f", the downloaded versions in {store}" if store else "")
             + ". Other Apps that use its models get their own settings back.",
             f"这会从这台电脑移除 {name}：它的后台服务和登录时启动"
             + (f"、命令 {command}" if command else "")
             + (f"、{store} 中下载的版本" if store else "")
             + "。使用它的模型的其他 App 会恢复自己原来的设置。"))
    print(tr(f"Your data is in {found.state}"
             + (f", and what the App keeps in {found.app_data}." if found.app_data else "."),
             f"你的数据在 {found.state}" + (f"，App 保存的内容在 {found.app_data}。" if found.app_data else "。")))
    data = bool(args.remove_data) and found.own_folder
    if args.remove_data and not data:
        print(tr("That folder is kept. ", "该文件夹会保留。") + uninstall.why_kept(), file=sys.stderr)
    try:
        if not args.yes:
            if _ask(tr("Uninstall? [y/N] ", "确定卸载？[y/N] ")) not in ("y", "yes"):
                print(tr("Nothing was removed.", "没有移除任何内容。"))
                return 0
            if not args.remove_data and not args.keep_data and found.own_folder:
                print(tr(f"\nKeep your data? It holds {_what_is_in(found)}. OpenProgram finds it again when you "
                         "install it later. Deleted, it cannot be restored.",
                         f"\n是否保留数据？其中有{_what_is_in(found)}。以后重新安装时 OpenProgram 会再次使用它。删除后无法恢复。"))
                data = _ask(tr("Type DELETE to delete it, or press Enter to keep it: ",
                               "输入 DELETE 删除数据，或按 Enter 保留：")) == "delete"
            elif data:
                print(tr(f"\nYour data is deleted too: {_what_is_in(found)}. It cannot be restored.",
                         f"\n你的数据也会被删除：{_what_is_in(found)}。删除后无法恢复。"))
                if _ask(tr("Type DELETE to go on: ", "输入 DELETE 继续：")) != "delete":
                    print(tr("Nothing was removed.", "没有移除任何内容。"))
                    return 0
    except (KeyboardInterrupt, EOFError):
        print(tr("\nNothing was removed.", "\n没有移除任何内容。"))
        return 130
    with explicit_act():  # The person confirmed it: the key OpenProgram saved for Zed goes out of the keychain.
        problems = uninstall.remove(found, data=data)
    if not data or any(uninstall.says_kept(problem) for problem in problems):
        print(tr(f"Your data stays in {found.state}.", f"你的数据保留在 {found.state}。"))
    if found.apps:
        print(tr(f"The App itself is still installed: {', '.join(found.apps)}. Remove it as any other App of this "
                 "computer.",
                 f"App 本身仍已安装：{'、'.join(found.apps)}。请像移除这台电脑上的其他 App 一样移除它。"))
    elif found.store is None:
        print(tr("The program itself was not installed by the OpenProgram installer. Remove it the way it was "
                 "installed: the App as any other App, a Python package with pip.",
                 "程序本身不是由 OpenProgram 安装程序安装的。请按安装时的方式移除：App 像其他 App 一样移除，Python 包用 pip 移除。"))
    for path in found.other_profiles:
        print(tr(f"Another profile keeps its data in {path}.", f"另一个配置档的数据保留在 {path}。"))
    for problem in problems:
        print(tr("[warn] ", "[警告] ") + problem, file=sys.stderr)
    return 1 if problems or args.remove_data and not data else 0


__all__ = ["cmd_uninstall"]
