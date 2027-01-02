"""``openprogram projects commands | run | prepare | trust``: what a project's folder offers and brings.

The commands run as managed processes, as they do from a chat
(``openprogram.host.project_commands``): the open App shows them too. Here
their output is followed; Ctrl+C stops the command.
"""
from __future__ import annotations

import os
import sys
from typing import Any, Callable

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table

#: The exit code of a command stopped with Ctrl+C, as shells give it.
INTERRUPTED = 130


def _folder(path: str | None) -> str:
    return os.path.abspath(os.path.expanduser(path or os.getcwd()))


def _missing(folder: str, as_json: bool) -> int | None:
    return None if os.path.isdir(folder) else emit_error(
        tr(f"The folder {folder} does not exist", f"文件夹 {folder} 不存在"), as_json=as_json)


def follow(process_id: str) -> dict[str, Any] | None:
    """Print what the process writes until it ends; how the run stands then."""
    from openprogram.host import project_commands
    from openprogram.host.processes import ProcessStore, channel
    from openprogram.host.processes.store import LIVE

    store, place, shown = ProcessStore(), 0, ""
    while True:
        record = store.get(process_id)
        # Read after the state, so that the last reading has all of it.
        live = record is not None and record["status"] in LIVE
        part = store.output_since(process_id, place) if record is not None else None
        if part is not None:
            text = "".join(body for _at, _end, body in part.segments)
            # The unfinished line was printed as far as it went; one that was drawn again starts over.
            whole = text + part.open
            sys.stdout.write(whole[len(shown):] if whole.startswith(shown) else "\r" + whole)
            sys.stdout.flush()
            place, shown = part.next, part.open
        if not live:
            break
        with channel.Watch(record) as watch:
            watch.wait(1.0)
    if shown:
        print()
    return project_commands.wait(process_id, 0)


def _run_and_follow(folder: str, start: Callable[[], dict[str, Any]], what: str) -> int:
    from openprogram.host import project_commands
    from openprogram.runtime.execution.run_control import as_conversation

    try:
        run = as_conversation(project_commands.folder_owner(folder), start)
    except (project_commands.NotStarted, ValueError) as exc:
        return emit_error(said(exc), hint=f"openprogram projects commands --path \"{folder}\"")
    print(f"$ {run['command']}", file=sys.stderr)
    try:
        ended = follow(run["id"])
    except KeyboardInterrupt:
        project_commands.stop(folder, run["name"])
        print(tr(f"\n{what} stopped.", f"\n{what}：已停止。"), file=sys.stderr)
        return INTERRUPTED
    if ended is None or ended["status"] == "unknown":
        return emit_error(tr(f"The end of {what} was not seen", f"{what}：没有得到结束状态"))
    if ended["status"] == "stopped":
        print(tr(f"{what} stopped.", f"{what}：已停止。"), file=sys.stderr)
        return INTERRUPTED
    if ended["status"] == "failed":
        code = ended["exit_code"]
        shown = code if code is not None else "?"
        print(tr(f"{what} failed (exit code {shown}).", f"{what}：失败（退出码 {shown}）。"), file=sys.stderr)
        return code if isinstance(code, int) and 0 < code < 256 else 1
    return 0


def _cmd_commands(args) -> int:
    from openprogram.host import project_commands
    from openprogram.state.store.project import command_settings

    as_json, folder = bool(args.json), _folder(args.path)
    if (refused := _missing(folder, as_json)) is not None:
        return refused
    try:
        if args.add:
            name, command = args.add
            known = {item["name"] for item in command_settings.get(folder)["buttons"]}
            command_settings.set_button(folder, name, command, below=args.below, replaces=name if name in known else "")
        for name in args.remove or ():
            command_settings.remove_button(folder, name)
        if args.show_hidden:
            command_settings.set_folder(folder, hidden=[])
        given: dict[str, Any] = {}
        if args.prepare is not None:
            given["prepare"] = None if args.prepare == "auto" else args.prepare
        if args.prepare_new is not None:
            given["prepare_new"] = args.prepare_new == "on"
        if given:
            project_commands.set_preparation(folder, **given)
    except ValueError as exc:
        return emit_error(said(exc), as_json=as_json, code=2)
    shown = project_commands.listed(folder)
    if as_json:
        emit_json(shown)
        return 0
    rows = [[item["name"], (item["run"] or {}).get("status", "-"), item["command"], item["source"] or tr("own", "自定义")]
            for item in shown["commands"]]
    print(format_table([tr("name", "名称"), tr("last run", "上次运行"), tr("command", "命令"), tr("from", "来源")], rows) if rows else
          tr("The project's files offer no command. Add one: openprogram projects commands --add NAME COMMAND",
             "项目文件没有提供命令。添加一条：openprogram projects commands --add 名称 命令"))
    if shown["hidden"]:
        print(tr(f"Hidden: {', '.join(shown['hidden'])} (--show-hidden brings them back)",
                 f"已隐藏：{'、'.join(shown['hidden'])}（用 --show-hidden 恢复显示）"))
    if prepare := shown["prepare"]:
        when = (tr("runs in every new worktree", "在每个新 worktree 中自动运行") if prepare["for_new"]
                else tr("not run by itself; --prepare-new on changes that", "不自动运行；可用 --prepare-new on 开启"))
        command = prepare["command"] or tr("nothing is needed", "不需要准备")
        print(tr(f"Prepare: {command} ({when})", f"准备命令：{command}（{when}）"))
        if prepare["due"]:
            print(tr("This folder is not prepared yet: openprogram projects prepare",
                     "这个文件夹尚未准备：openprogram projects prepare"))
    return 0


def _cmd_run(args) -> int:
    from openprogram.host import project_commands

    folder = _folder(args.path)
    if (refused := _missing(folder, False)) is not None:
        return refused
    return _run_and_follow(folder, lambda: project_commands.run(folder, args.name), args.name)


def _cmd_prepare(args) -> int:
    from openprogram.host import project_commands

    folder = _folder(args.path)
    if (refused := _missing(folder, False)) is not None:
        return refused
    return _run_and_follow(folder, lambda: project_commands.prepare(folder), tr("Preparing the folder", "准备文件夹"))


def prepare_made_worktree(folder: str, *, follow_output: bool) -> dict[str, Any] | None:
    """A worktree was made on the command line: run what the project has for new ones, or say what it offers."""
    from openprogram.host import project_commands
    from openprogram.runtime.execution.run_control import as_conversation

    run = as_conversation(project_commands.folder_owner(folder), lambda: project_commands.prepare_new(folder))
    if not follow_output:
        return run
    if run is None:
        offer = project_commands.offered_preparation(folder)
        if offer is not None and offer.missing:
            print(tr(f"Its packages are not installed: openprogram projects prepare \"{folder}\"  ({offer.command})",
                     f"尚未安装软件包：openprogram projects prepare \"{folder}\"  （{offer.command}）"))
    elif run.get("error"):
        print(tr(f"It is not prepared: {run['error']} The worktree can be used all the same.",
                 f"尚未准备：{run['error']} worktree 仍可使用。"), file=sys.stderr)
    else:
        print(f"$ {run['command']}", file=sys.stderr)
        try:
            ended = follow(run["id"])
        except KeyboardInterrupt:
            ended = project_commands.stop(folder, project_commands.PREPARE)
        if ended is None or ended["status"] != "passed":
            print(tr("Preparing it did not finish; the worktree can be used all the same.",
                     "准备没有完成；worktree 仍可使用。"), file=sys.stderr)
    return run


_KINDS = {"instructions": ("instructions to the agent", "给 Agent 的指令"), "command": ("slash command", "斜杠命令"),
          "agent": ("agent", "Agent"), "plugins": ("plugins to load", "要加载的插件"),
          "settings": ("settings; can hold hooks", "设置；可能包含钩子"),
          "servers": ("MCP servers to start", "要启动的 MCP 服务器"), "script": ("script that is run", "会运行的脚本"),
          "skill": ("skill", "技能"), "setup": ("command that prepares a new worktree", "准备新 worktree 的命令")}


_PARTIAL = ("The folder is too large to be looked through completely: the agent may come upon a file that is not listed here.",
            "文件夹过大，未能完整查看：Agent 可能遇到这里没有列出的文件。")


#: Whatever holds for the others: ``state.safeguards.project_files``.
_EXCEPT = (" Skills, commands, agents, output styles and OpenProgram's hooks are used once you trust them.",
           "技能、命令、Agent、输出风格和 OpenProgram 的钩子在你信任之后才会使用。")


def _standing(review) -> str:
    if review.by == "setting":
        # The project's hooks alone wait for an answer then.
        hooks = (tr(", except this project's hooks, as you chose.", "；按你的选择，不使用这个项目的钩子。") if review.declined else
                 tr(", this project's hooks as you agreed.", "；按你的同意使用这个项目的钩子。") if review.agreed else tr(".", "。"))
        return tr("New folders are not reviewed (setting tools.review_new_folders); the files of every folder are used",
                  "不审查新文件夹（设置 tools.review_new_folders）；会使用每个文件夹中的文件") + hooks
    if review.state == "all":
        if review.by == "update":
            return tr("The files of this folder are used; it was in use before files were reviewed.",
                      "会使用这个文件夹中的文件；它在引入文件审查之前已在使用。") + tr(*_EXCEPT)
        return tr("The files of this folder are used, later ones too.", "会使用这个文件夹中的文件，包括以后新增的。")
    if review.state == "off":
        return tr("None of the files this folder brings is used.", "不使用这个文件夹带有的任何文件。")
    if review.agreed or review.declined:
        parts = [what + tr(": ", "：") + tr(", ", "、").join(names) for what, names in
                 ((tr("Used as you agreed", "已同意使用"), review.agreed),
                  (tr("Left out as you chose", "已选择不使用"), [item.path for item in review.declined]))
                 if names]
        return "\n".join(parts)
    return tr("This folder brings no file that instructs the agent or runs programs.",
              "这个文件夹没有向 Agent 下达指令或运行程序的文件。")


def _cmd_trust(args) -> int:
    from openprogram.interfaces.cli import terminal
    from openprogram.state.store.project import folder_trust

    as_json, there = bool(args.json), None
    engine = f"{args.agent}-harness" if args.agent else ""
    if machine_id := getattr(args, "machine", ""):
        from openprogram.host.machines import folder_trust as elsewhere
        from openprogram.host.machines import get_machine

        there, folder = get_machine(machine_id), args.path or ""
        if there is None or not there.remote_files:
            return emit_error(tr(f"There is no other machine {machine_id!r} that keeps files of its own",
                                 f"没有另一台保存自己文件的机器 {machine_id!r}"), as_json=as_json,
                              hint="openprogram machines list")
        if not folder:
            return emit_error(tr("Name the folder on the machine", "请指定机器上的文件夹"), as_json=as_json, code=2)
    else:
        folder = _folder(args.path)
        if (refused := _missing(folder, as_json)) is not None:
            return refused

    def look():
        return elsewhere.review(there, folder, engine) if there is not None else folder_trust.review(folder, engine)

    try:
        review = look()
    except ConnectionError as exc:
        place = there.name if there else folder
        return emit_error(tr(f"{place} does not answer: {exc}", f"{place} 没有响应：{said(exc)}"), as_json=as_json)
    answer = args.answer
    only = [name.replace("\\", "/") for name in args.only or ()]
    if only:
        known = {item.path for item in review.pending}
        if answer != "files":
            return emit_error(tr("--only goes with --yes", "--only 需要与 --yes 一起使用"), as_json=as_json, code=2)
        if missing := [name for name in only if name not in known]:
            return emit_error(tr(f"{', '.join(missing)} does not wait for a review", f"{'、'.join(missing)} 没有等待审查"), as_json=as_json,
                              hint=f"openprogram projects trust \"{folder}\"")
    if not answer and review.pending and not as_json:
        for item in review.pending:
            about = tr(*_KINDS.get(item.kind, (item.kind, item.kind)))
            if item.named_by:
                about += tr(f", named by {', '.join(item.named_by)}", f"，由 {'、'.join(item.named_by)} 引用")
            if item.changed:
                about += tr(", changed since you agreed", "，在你同意后有更改")
            print(tr(f"--- {item.path} ({about})", f"--- {item.path}（{about}）"))
            shown = item.public()
            # Codes that would draw over it, or hide a part, are written as numbers (``folder_trust.visible``).
            print(shown["text"].rstrip())
            if shown["marked"]:
                print(tr("... it holds characters that a page does not show, written as [U+...] above",
                         "... 其中有不可见的字符，上面写作 [U+...]"))
            if shown["cut"]:
                whole = (os.path.join(review.folder, item.path) if there is None
                         else tr(f"{review.folder}/{item.path} on {there.name}", f"{there.name} 上的 {review.folder}/{item.path}"))
                print(tr(f"... the file goes on ({item.size} bytes); read all of it in {whole}",
                         f"... 文件还有后续内容（共 {item.size} 字节）；完整内容见 {whole}"))
        if review.partial:
            print(tr(*_PARTIAL))
        count = len(review.pending)
        print(tr(f"\n{count} file{'s' if count > 1 else ''} of {review.folder} instruct{'' if count > 1 else 's'} the agent or "
                 f"run{'' if count > 1 else 's'} programs, and {'are' if count > 1 else 'is'} not used until you agree.",
                 f"\n{review.folder} 中有 {count} 个文件会向 Agent 下达指令或运行程序，在你同意之前不会使用。"))
        if not (terminal.is_tty(sys.stdin) and terminal.is_tty(sys.stdout)):
            print(tr("Use them: openprogram projects trust --yes   every file of this folder: --always   none: --never",
                     "使用这些文件：openprogram projects trust --yes   使用此文件夹的所有文件：--always   都不使用：--never"))
            return 0
        try:
            typed = input(tr("Use these files? [y]es, [a]lways trust this folder, [n]ever, Enter decides later: ",
                             "使用这些文件吗？[y] 使用，[a] 始终信任此文件夹，[n] 不使用，按 Enter 以后再决定：")).strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        answer = {"y": "files", "yes": "files", "a": "always", "always": "always", "n": "off", "never": "off"}.get(typed, "")
    if answer:
        try:
            # A file is not used without the scripts that it names.
            taken = {item.path: item.sha256 for item in review.pending
                     if not only or item.path in only or set(item.named_by) & set(only)}
            others = {item.path: item.sha256 for item in review.pending if item.path not in taken}
            if there is not None:
                elsewhere.decide(there, folder, answer, taken, others)
            else:
                folder_trust.decide(folder, answer, taken, others)
            review = look()
        except (ValueError, OSError) as exc:
            return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json(review.public())
    elif review.pending:
        waiting = tr(", ", "、").join(item.path for item in review.pending)
        print(tr("Nothing was changed; the files are not used.", "没有任何改动；不会使用这些文件。") if not answer else
              tr(f"Waiting for your review: {waiting}", f"等待你审查：{waiting}"))
    else:
        print(_standing(review) + (f"\n{tr(*_PARTIAL)}" if review.partial else ""))
    return 0


def notice(folder: str, review_with: str = "") -> str:
    """What a run without a window, or a chat whose own command is ``review_with``, says about files that are
    left out of it; else ``""``."""
    from openprogram.state.store.project import folder_trust

    try:
        waiting = [item.path for item in folder_trust.review(folder).pending]
    except OSError:
        return ""
    if not waiting:
        return ""
    names = tr(", ", "、").join(waiting[:3]) + (tr(", ...", " 等") if len(waiting) > 3 else "")
    if review_with:
        return tr(f"Files of this folder instruct the agent or run programs: {names}. Not used until you agree: {review_with}",
                  f"此文件夹中有向 Agent 下达指令或运行程序的文件：{names}。在你同意之前不会使用：{review_with}")
    return tr(f"Not used until you agree: {names}. Review with: openprogram projects trust "
              f"({folder_trust.ENVIRONMENT}=1 uses the files of every folder)",
              f"在你同意之前不会使用：{names}。查看这些文件：openprogram projects trust"
              f"（设置 {folder_trust.ENVIRONMENT}=1 会使用每个文件夹中的文件）")


def dispatch(verb: str, args) -> int:
    return {"commands": _cmd_commands, "run": _cmd_run, "prepare": _cmd_prepare, "trust": _cmd_trust}[verb](args)


def in_chat(verb: str, folder: str, name: str = "", session_id: str = "") -> int:
    """``/trust`` and ``/run [name]`` of the chat without the full-screen interface."""
    from argparse import Namespace

    if verb == "trust":
        agent, machine = "", ""
        if session_id:
            from openprogram.host.machines.folder_trust import place_of
            from openprogram.runtime.conversation.session_settings.session_model import read_session_chat_model
            from openprogram.runtime.harnesses import is_harness_provider
            from openprogram.state.store.project.project_store import project_for_session

            provider, _model = read_session_chat_model(session_id)
            agent = provider.removesuffix("-harness") if provider and is_harness_provider(provider) else ""
            if (place := place_of(project_for_session(session_id))) is not None:
                machine, folder = place[0].id, place[1]
        return _cmd_trust(Namespace(path=folder, json=False, answer="", only=None, agent=agent, machine=machine))
    if name:
        from openprogram.host.project_commands import commands

        known = {item.name.lower(): item.name for item in commands(folder)}
        if name.lower() == "prepare" and "prepare" not in known:
            return _cmd_prepare(Namespace(path=folder))
        return _cmd_run(Namespace(path=folder, name=known.get(name.lower(), name)))
    shown = _cmd_commands(Namespace(path=folder, json=False, add=None, below="", remove=None, show_hidden=False,
                                    prepare=None, prepare_new=None))
    print(tr("Run one: /run NAME, or /run prepare", "运行其中一条：/run 名称，或 /run prepare"))
    return shown


__all__ = ["dispatch", "follow", "in_chat", "notice", "prepare_made_worktree"]
