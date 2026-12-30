"""Slash-command dispatch + per-verb handlers for the CLI chat REPL.

Command existence, help text, and completion all come from the unified
six-layer registry in ``openprogram/runtime/commands`` — the same table the Web
composer reads. The REPL registers its local actions into the registry's
``builtin`` layer (handler = the action name as a marker string) and
keeps ``_LOCAL_ACTIONS`` mapping each marker back to the local
implementation. Commands from every other layer (plugin / mcp / skill /
user / project) resolve through the same registry: their rendered body
is sent to the agent as this turn's message, matching the Web
composer's "expand into message" semantics.
"""
from __future__ import annotations

import logging
import os

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.terminal import cells

_log = logging.getLogger(__name__)


# Builtin REPL actions: (name, aliases, argument_hint, description in English
# and Chinese). Registered into the commands registry at dispatch time; /help
# reads back from the registry, never from this table.
_BUILTIN_SPECS: list[tuple[str, tuple[str, ...], str, tuple[str, str]]] = [
    ("help", ("h", "?"), "", ("list all slash commands", "列出所有斜杠命令")),
    ("web", (), "[port]", ("launch the Web UI in your browser", "在浏览器中打开网页界面")),
    ("model", (), "[provider/id]", ("show or switch the chat model", "查看或切换对话模型")),
    ("agent", (), "[id]", ("list agents or set the default", "列出 Agent，或设置默认 Agent")),
    ("new", (), "", ("start a fresh session (TUI; the Rich REPL prints a hint)", "开始新对话（用于终端界面；纯文本聊天只显示提示）")),
    ("copy", (), "", ("copy the last assistant reply to the clipboard", "把最近一条回复复制到剪贴板")),
    ("tools", (), "", ("list available tools", "列出可用的工具")),
    ("skills", (), "", ("list discovered skills", "列出找到的技能")),
    ("programs", (), "",
     ("list Programs: tools, applications, your packages and harnesses",
      "列出 Program：工具、应用、你的包和 Harness")),
    ("mcp", (), "[verb]",
     ("manage MCP servers: list (default), show <name>, restart <name>, "
      "enable <name>, disable <name>, rm <name>, services, connect <service>, "
      "signin <name>, finish <name>, cancel <name>",
      "管理 MCP 服务器：list（默认）、show <名称>、restart <名称>、"
      "enable <名称>、disable <名称>、rm <名称>、services、connect <服务>、"
      "signin <名称>、finish <名称>、cancel <名称>")),
    ("session", (), "", ("show the current session id + agent", "显示当前对话的 ID 和 Agent")),
    ("jobs", (), "[job_id]", ("show canonical resource state for background jobs", "显示后台任务的资源状态")),
    ("login", (), "<channel> [--id X]",
     ("log in to a channel bot (wechat: QR, others: paste token). "
      "Also wires inbound messages to this agent.",
      "登录渠道机器人（wechat 扫码，其他渠道粘贴 token），并把收到的消息交给此 Agent。")),
    ("attach", (), "<channel> <peer> [--account X] [--kind direct|group]",
     ("route a specific channel peer's messages into this session "
      "(auto-starts the channels worker)",
      "把某个渠道对端的消息转入此对话（自动启动渠道 worker）")),
    ("detach", (), "<channel> <peer> [--account X] [--kind ...]",
     ("remove the alias for a channel peer", "解除渠道对端的绑定")),
    ("connections", ("conns",), "",
     ("list every channel peer currently aliased to this session", "列出绑定到此对话的所有渠道对端")),
    ("goal", (), "[prompt | clear]",
     ("run the Goal Workflow with current session context "
      "(bare /goal shows status; clear/stop/off/cancel removes it)",
      "以当前对话的上下文运行 Goal 工作流（只输入 /goal 显示状态；clear、stop、off、cancel 移除它）")),
    ("compact", (), "[tokens]",
     ("compress conversation history (optionally keep this many recent tokens)",
      "压缩对话历史（可指定保留最近多少 token）")),
    ("btw", (), "<question>",
     ("ask a side question about the conversation; it is not part of it", "就当前对话提一个附带问题，它不会加入对话")),
    ("compare", (), "<message> | take N",
     ("send a message to the models compared last, and go on from reply N; `openprogram compare -h` names others",
      "把一条消息发给上次比较的模型，并从第 N 个回复继续；`openprogram compare -h` 说明怎样换用其他模型")),
    ("context", (), "", ("show token distribution across context window", "显示上下文窗口的 token 分布")),
    ("rewind", (), "[n]", ("roll back code + conversation to a chosen point", "把代码和对话回退到选定的位置")),
    ("sandbox", (), "",
     ("toggle system sandbox (restrict bash to cwd writes only)", "开关系统沙箱（bash 只能写入当前目录）")),
    ("profile", (), "[name]",
     ("show or switch active profile (restart required to switch)", "查看或切换当前 profile（切换后需要重新启动）")),
    ("run", (), "[name]",
     ("list the commands of this project, or run one: start, test, build, prepare",
      "列出此项目的命令，或运行其中一个：start、test、build、prepare")),
    ("trust", (), "",
     ("review the files of this folder that instruct the agent or run programs", "检查此文件夹中会指示 Agent 或运行程序的文件")),
    ("clear", (), "", ("clear the screen", "清屏")),
    ("quit", ("q", "exit"), "", ("exit", "退出")),
]


def register_repl_builtins() -> None:
    """(Re-)register every REPL action into the commands registry's
    builtin layer. Idempotent and cheap (in-memory dict writes), so the
    dispatcher calls it per slash — that also survives test helpers
    wiping the registry. ``reload()`` never touches the builtin bucket.
    """
    from openprogram.runtime.commands.registry import register_builtin
    for name, aliases, hint, desc in _BUILTIN_SPECS:
        register_builtin(
            name, handler=name, description=tr(*desc),
            argument_hint=hint, aliases=list(aliases),
        )


_VALID_CHANNELS = ("wechat", "telegram", "discord", "slack", "feishu", "dingtalk")


def _parse_kv_args(args: list[str]) -> tuple[list[str], dict[str, str]]:
    """Split [flag, value, positional, ...] into (positionals, flags).

    Supports both ``--account=work`` and ``--account work``.
    """
    positionals: list[str] = []
    flags: dict[str, str] = {}
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("--"):
            key, _, val = a.partition("=")
            key = key[2:]
            if val:
                flags[key] = val
            elif i + 1 < len(args):
                flags[key] = args[i + 1]
                i += 1
            else:
                flags[key] = ""
        else:
            positionals.append(a)
        i += 1
    return positionals, flags


def _handle_slash(cmd: str, console, rt,
                  agent=None, session_id: str = "") -> bool:
    """Resolve a /slash command through the unified commands registry
    and run it. Return True if the session should exit."""
    register_repl_builtins()
    from openprogram.runtime.commands.dispatch import invoke

    raw = cmd[1:].strip() if cmd.startswith("/") else cmd.strip()
    if not raw:
        return _handle_help(console, session_id)

    project = _project_folder(session_id)
    res = invoke(cmd, session_id=session_id, project=project)
    if res.kind == "error":
        # Registry names are case-sensitive; the old REPL lowercased
        # verbs, so retry lowercased before giving up (/HELP works).
        head, _, rest = raw.partition(" ")
        if head != head.lower():
            res = invoke("/" + head.lower() + ((" " + rest) if rest else ""),
                         session_id=session_id, project=project)

    if res.kind == "local":
        action = _LOCAL_ACTIONS.get(res.local_handler)
        if action is not None:
            return action(res.raw_args.split(), console, rt, agent, session_id)
        if callable(res.local_handler):
            # Builtin registered by other host code with a real handler
            # (contract: handler(session_ctx, raw_args) -> result dict).
            out = res.local_handler(
                # This REPL runs in the person's terminal (``/terminal-setup``).
                {"session_id": session_id, "cwd": os.getcwd(), "terminal_env": dict(os.environ)},
                res.raw_args,
            )
            if isinstance(out, dict) and out.get("text"):
                console.print(str(out["text"]), markup=False)
            if isinstance(out, dict) and out.get("send_text") and agent is not None and session_id:
                # The command goes on as a message of the conversation (/research, /routine run).
                from openprogram.interfaces.cli.repl.turn import _run_turn_with_history
                _run_turn_with_history(agent, session_id, str(out["send_text"]), console=console)
            return bool(isinstance(out, dict) and out.get("exit"))
        console.print(
            tr(f"[yellow]/{res.command_name} has no local implementation "
               "in this REPL.[/]",
               f"[yellow]纯文本聊天中不能使用 /{res.command_name}。[/]")
        )
        return False

    if res.kind == "prompt":
        # plugin / skill / user / project command: the rendered body
        # becomes this turn's message — same expansion semantics as the
        # Web composer (which drops the rendered text into the textarea
        # and the user sends it).
        if agent is None or not session_id:
            console.print(tr("[yellow]No active session to run this command in.[/]", "[yellow]没有可以运行此命令的对话。[/]"))
            return False
        from openprogram.interfaces.cli.repl.turn import _run_turn_with_history
        console.print(tr(f"[dim]Expanding /{res.command_name} ({res.source})...[/]",
                         f"[dim]正在展开 /{res.command_name}（{res.source}）...[/]"))
        _run_turn_with_history(agent, session_id, res.rendered, console=console)
        return False

    if res.kind == "mcp_prompt":
        # MCP prompt bodies live on the server; live clients run in the
        # worker process, which this Rich REPL doesn't have.
        console.print(
            tr(f"[yellow]/{res.command_name} is an MCP prompt — it needs a "
               "running worker. Use the TUI (openprogram tui) or the Web UI.[/]",
               f"[yellow]/{res.command_name} 是 MCP 提示词，需要正在运行的 worker。"
               "请使用终端界面（openprogram tui）或网页界面。[/]")
        )
        return False

    if res.kind == "untrusted":
        console.print(res.error, style="yellow", markup=False)
        return False

    console.print(tr(f"[yellow]Unknown command: /{raw.split()[0]}[/]  (try /help)",
                     f"[yellow]没有命令 /{raw.split()[0]}[/]（用 /help 查看命令）"))
    return False


def _project_folder(session_id: str):
    """The conversation's project, or the folder this terminal is in."""
    from openprogram.state.store.project.current import current_folder

    return (current_folder(session_id) if session_id else None) or os.getcwd()


def _handle_help(console, session_id: str = "") -> bool:
    """Render /help from the registry — every source, one table."""
    from rich.table import Table
    from openprogram.runtime.commands import list_all
    tbl = Table(show_header=False, box=None, padding=(0, 2))
    tbl.add_column(style="bold cyan")
    tbl.add_column(style="dim")
    for spec in list_all(project=_project_folder(session_id)):
        if not spec.user_invocable:
            continue
        hint = spec.raw.argument_hint if spec.raw else ""
        name = f"/{spec.name}" + (f" {hint}" if hint else "")
        desc = spec.to_view()["description"]
        if spec.source != "builtin":
            # Skill/plugin descriptions run to paragraphs — keep help scannable.
            if len(desc) > 100:
                desc = desc[:100] + "..."
            desc = f"{desc}  {spec.source_label}" if desc else spec.source_label
        tbl.add_row(name, desc)
    console.print(tbl)
    return False


def _handle_quit(console) -> bool:
    console.print(tr("[dim]Goodbye.[/]", "[dim]再见。[/]"))
    return True


def _handle_web(args: list[str], console) -> bool:
    from openprogram.operations.worker.lifecycle import resolve_worker_port
    port = resolve_worker_port()
    if args:
        try:
            port = int(args[0])
        except ValueError:
            console.print(tr(f"[yellow]Invalid port: {args[0]!r}[/]", f"[yellow]端口无效：{args[0]!r}[/]"))
            return False
    console.print(tr(f"[dim]Starting Web UI at http://localhost:{port} ...[/]",
                     f"[dim]正在启动网页界面 http://localhost:{port} ...[/]"))
    from openprogram.interfaces.cli.application import _cmd_web  # lazy to avoid cycle
    _cmd_web(port, True)
    return True


def _handle_tools_list(console) -> bool:
    from openprogram.interfaces.cli.repl.banner import _tool_inventory
    count, names = _tool_inventory()
    console.print(tr(f"[bold]{count} tools[/]", f"[bold]{count} 个工具[/]"))
    for n in names:
        console.print(f"  [cyan]{n}[/]")
    return False


def _handle_skills_list(console) -> bool:
    from openprogram.interfaces.cli.repl.banner import _skill_inventory
    count, items = _skill_inventory()
    console.print(tr(f"[bold]{count} skills[/]", f"[bold]{count} 个技能[/]"))
    for name, desc in items:
        short = (desc[:80] + "...") if len(desc) > 80 else desc
        console.print(f"  [magenta]{name}[/]  [dim]{short}[/]")
    return False


#: The kinds and states of ``program_rows`` in Chinese.
_PROGRAM_WORDS_ZH = {
    "application": "应用", "package": "包", "harness": "Harness", "loaded": "已加载", "installed": "已安装",
    "enabled": "已启用", "disabled": "已停用", "error": "出错", "needs trust": "需要信任", "not recorded": "未登记",
}


def _handle_programs_list(console) -> bool:
    from openprogram.interfaces.cli.commands.capabilities.programs import program_rows
    rows = [row for row in program_rows() if row["kind"] != "tool"]
    console.print(tr(f"[bold]{len(rows)} programs[/] [dim](tools: /tools)[/]",
                     f"[bold]{len(rows)} 个 Program[/] [dim]（工具见 /tools）[/]"))
    for row in rows:
        kind, state = (tr(word, _PROGRAM_WORDS_ZH.get(word, word)) for word in (row["kind"], row["state"]))
        console.print(f"  [yellow]{row['name']}[/]  [dim]{kind}, {state}[/]")
    return False


def _handle_session_info(console, agent, session_id: str) -> bool:
    none = tr("(none)", "（无）")
    console.print(tr(f"[bold]session:[/] {session_id or none}", f"[bold]对话：[/]  {session_id or none}"))
    console.print(tr(f"[bold]agent:[/]   {agent.id if agent else none}", f"[bold]Agent：[/] {agent.id if agent else none}"))
    return False


def _handle_clear(console) -> bool:
    console.clear()
    return False


def _handle_profile(args: list[str], console) -> bool:
    from openprogram.state.paths import get_active_profile, get_state_dir, set_active_profile
    if not args:
        profile = get_active_profile() or "default"
        console.print(tr(f"[bold]profile:[/] {profile}", f"[bold]profile：[/]{profile}"))
        console.print(tr(f"[dim]state dir: {get_state_dir()}[/]", f"[dim]状态目录：{get_state_dir()}[/]"))
        return False
    target = args[0]
    set_active_profile(None if target == "default" else target)
    console.print(
        tr(f"[yellow]Profile set to {target!r}.[/]  "
           "Switching mid-session leaves your chat runtime bound to the "
           "old profile's credentials. Re-launch to pick up the new "
           "profile fully:",
           f"[yellow]profile 已设为 {target!r}。[/]"
           "当前聊天仍在使用原来 profile 的凭据，重新启动后才会完全切换：")
    )
    restart_hint = (
        f"  openprogram --profile {target}"
        if target != "default" else "  openprogram"
    )
    console.print(f"[cyan]{restart_hint}[/]")
    console.print(tr("[dim]Exiting so you can restart cleanly.[/]", "[dim]即将退出，以便你重新启动。[/]"))
    return True


def _handle_jobs(args: list[str], console, session_id: str) -> bool:
    """Print the same JobResourceView DTO consumed by other surfaces."""
    from openprogram.interfaces.cli.commands.conversations.jobs import job_resource_payload

    payload = job_resource_payload(
        job_id=args[0] if args else None,
        session_id=session_id,
    )
    console.print_json(data=payload)
    return False


# Marker string (as registered via ``register_repl_builtins``) → local
# implementation. Uniform adapter signature:
# ``(args, console, rt, agent, session_id) -> should_exit``.
_LOCAL_ACTIONS = {
    "help": lambda args, console, rt, agent, sid: _handle_help(console, sid),
    "quit": lambda args, console, rt, agent, sid: _handle_quit(console),
    "web": lambda args, console, rt, agent, sid: _handle_web(args, console),
    "model": lambda args, console, rt, agent, sid: _handle_model(args, console, agent),
    "agent": lambda args, console, rt, agent, sid: _handle_agent_switch(args, console, agent),
    "new": lambda args, console, rt, agent, sid: _handle_new_session(console),
    "copy": lambda args, console, rt, agent, sid: _handle_copy(console, agent, sid),
    "tools": lambda args, console, rt, agent, sid: _handle_tools_list(console),
    "skills": lambda args, console, rt, agent, sid: _handle_skills_list(console),
    "programs": lambda args, console, rt, agent, sid: _handle_programs_list(console),
    "mcp": lambda args, console, rt, agent, sid: _handle_mcp(args, console),
    "clear": lambda args, console, rt, agent, sid: _handle_clear(console),
    "session": lambda args, console, rt, agent, sid: _handle_session_info(console, agent, sid),
    "jobs": lambda args, console, rt, agent, sid: _handle_jobs(args, console, sid),
    "login": lambda args, console, rt, agent, sid: _handle_login(args, console, agent),
    "attach": lambda args, console, rt, agent, sid: _handle_attach(args, console, agent, sid),
    "detach": lambda args, console, rt, agent, sid: _handle_detach(args, console),
    "connections": lambda args, console, rt, agent, sid: _handle_connections(console, sid),
    "profile": lambda args, console, rt, agent, sid: _handle_profile(args, console),
    "goal": lambda args, console, rt, agent, sid: _handle_goal(
        args, console, rt, sid,
    ),
    "compact": lambda args, console, rt, agent, sid: _handle_compact(args, console, sid),
    "btw": lambda args, console, rt, agent, sid: _handle_side_question(args, console, sid),
    "compare": lambda args, console, rt, agent, sid: _handle_compare(args, console, sid),
    "context": lambda args, console, rt, agent, sid: _handle_context(console, agent, sid),
    "rewind": lambda args, console, rt, agent, sid: _handle_rewind(args, console, sid),
    "sandbox": lambda args, console, rt, agent, sid: _handle_sandbox(console),
    "run": lambda args, console, rt, agent, sid: _handle_run(args, console, agent, sid),
    "trust": lambda args, console, rt, agent, sid: _handle_trust(sid),
}


def _handle_trust(session_id: str) -> bool:
    from openprogram.interfaces.cli.commands.conversations.project_folder import in_chat

    in_chat("trust", str(_project_folder(session_id)), session_id=session_id)
    return False


def _handle_run(args: list[str], console, agent, session_id: str) -> bool:
    """``/run [name]``; the agent is asked about a failure when the person says so."""
    from openprogram.host import project_commands
    from openprogram.interfaces.cli.commands.conversations.project_folder import in_chat

    folder, name = str(_project_folder(session_id)), " ".join(args)
    in_chat("run", folder, name)
    if not name or agent is None or not session_id:
        return False
    listed = project_commands.listed(folder)
    runs = {row["name"].lower(): row["run"] for row in listed["commands"]}
    run = runs.get(name.lower()) or (name.lower() == "prepare" and (listed["prepare"] or {}).get("run")) or None
    if run is None or run["status"] != "failed":
        return False
    try:
        wanted = console.input(tr("Ask the agent about this failure? [y/N] ", "让 Agent 看看这次失败吗？[y/N] ")).strip().lower() in ("y", "yes")
    except (EOFError, KeyboardInterrupt):
        console.print()
        return False
    if wanted and (question := project_commands.question(folder, run["name"])):
        from openprogram.interfaces.cli.repl.turn import _run_turn_with_history
        _run_turn_with_history(agent, session_id, question, console=console)
    return False




def _handle_goal(args: list[str], console, rt, session_id: str) -> bool:
    """Start ordinary Goal chat work through canonical admission."""
    if not session_id:
        return _no_session(console)
    from openprogram.programs.tools.planning.goal import handle_goal_command
    out = handle_goal_command(session_id, " ".join(args))
    if out.get("text"):
        console.print(out["text"], markup=False)
    if not out.get("send_text"):
        return False
    try:
        from openprogram.programs.tools.planning.goal import chat
        result = chat.start_from_controls(session_id, source="tui")
        console.print(tr(f"Goal chat started: {result['execution_id']}", f"Goal 已开始：{result['execution_id']}"), markup=False)
    except Exception as e:  # noqa: BLE001 — surface, don't kill the REPL
        console.print(tr(f"\n[red]Goal failed: {type(e).__name__}: {e}[/]", f"\n[red]Goal 失败：{type(e).__name__}: {e}[/]"))
    return False


def _no_session(console) -> bool:
    console.print(tr("[yellow]No active session.[/]", "[yellow]当前没有对话。[/]"))
    return False


_NO_SIDE_ANSWER = {
    "no_question": ("Usage: /btw <question>", "用法：/btw <问题>"),
    "too_long": ("The question is too long.", "问题太长。"),
    "no_conversation": ("There is nothing in this conversation to ask about yet.", "这个对话还没有可以提问的内容。"),
    "no_model": ("No model is available. Choose one with /model first.", "没有可用的模型。请先用 /model 选择一个。"),
}
_NO_ANSWER = ("The model gave no answer. Ask again.", "模型没有给出回答，请再问一次。")


def _handle_side_question(args: list[str], console, session_id: str) -> bool:
    """Answer a question about the conversation without adding it (``side_question.answer``)."""
    from rich.text import Text

    from openprogram.runtime.conversation.turn_runtime import side_question

    try:
        with console.status(tr("Answering the side question...", "正在回答附带问题...")):
            answer = side_question.answer(session_id, " ".join(args))
    except KeyboardInterrupt:
        console.print(tr("[yellow]Stopped.[/]", "[yellow]已停止。[/]"))
    except side_question.SideQuestionError as exc:
        if exc.code == "failed":
            console.print(Text(tr(f"{exc.model or 'The model'} gave no answer: {exc.__cause__}",
                                  f"{exc.model or '模型'}没有给出回答：{exc.__cause__}"), style="red"))
            return False
        console.print(f"[yellow]{tr(*_NO_SIDE_ANSWER.get(exc.code, _NO_ANSWER))}[/]")
    except Exception as exc:  # noqa: BLE001 - said here; the chat goes on
        console.print(Text(tr("The model gave no answer: ", "模型没有给出回答：") + said(exc), style="red"))
    else:
        console.print(Text(answer))
    return False


def _handle_compare(args: list[str], console, session_id: str) -> bool:
    """One message to several models, through the Worker (``openprogram compare``)."""
    from argparse import Namespace

    from openprogram.interfaces.cli.commands.conversations.compare import dispatch_compare

    if not args:
        console.print(tr("[yellow]Usage: /compare <message>, then /compare take N[/]",
                         "[yellow]用法：先 /compare <消息>，再 /compare take N[/]"))
        return False
    place = int(args[1]) if len(args) == 2 and args[0].lower() == "take" and args[1].isdigit() else None
    dispatch_compare(Namespace(message=None if place else " ".join(args), models=None, tools=None, session=session_id,
                               take=place, again=None, estimate=False, json=False, in_chat=True), None)
    return False


def _handle_compact(args: list[str], console, session_id: str) -> bool:
    """Manual compaction — compress conversation history via LLM summary."""
    if not session_id:
        console.print(tr("[yellow]No active session[/]", "[yellow]当前没有对话[/]"))
        return False
    try:
        from openprogram.runtime.conversation.turn_runtime.titles import trigger_compaction

        # ``/compact [tokens]``: the optional argument is how many recent
        # tokens to keep uncompacted, as in the Web UI's compact command.
        keep_recent_tokens = None
        if args:
            try:
                keep_recent_tokens = int(args[0])
            except ValueError:
                console.print(tr("[yellow]Usage: /compact [recent tokens to keep][/]", "[yellow]用法：/compact [保留的最近 token 数][/]"))
                return False
        console.print(tr("[dim]Compacting conversation history...[/]", "[dim]正在压缩对话历史...[/]"))
        summarizing = tr("[dim]  LLM summarizing...[/]", "[dim]  模型正在生成摘要...[/]")

        def _emit(envelope: dict) -> None:
            data = envelope.get("data") or {}
            if data.get("type") == "compaction_started":
                console.print(summarizing)

        result = trigger_compaction(
            session_id,
            on_event=_emit,
            keep_recent_tokens=keep_recent_tokens,
        )

        summary = result.get("summary", "")
        # ``covered_count`` is how many messages the summary replaced.
        covered = result.get("covered_count") or result.get("message_count", 0)
        preview = summary[:200] + "..." if len(summary) > 200 else summary
        console.print(tr(f"[green]Compacted.[/]  Summarized {covered} messages.", f"[green]已压缩。[/]  为 {covered} 条消息生成了摘要。"))
        if preview:
            console.print(tr("Summary: ", "摘要：") + preview, style="dim", markup=False)
    except Exception as e:
        console.print(tr(f"[red]Compact failed: {type(e).__name__}: {e}[/]", f"[red]压缩失败：{type(e).__name__}: {e}[/]"))
    return False


def _handle_context(console, agent, session_id: str) -> bool:
    """Show token distribution across the context window."""
    try:
        from openprogram.runtime.context.token_accounting.tokens import real_context_window, estimate_message_tokens
        from openprogram.runtime.context.token_accounting.budget import default_allocator
        from openprogram.runtime.context.prompt_assembly.components import build_system_prompt
        from openprogram.state.store import _store as _store_var

        # agent.model 是 AgentModelRef(provider, id)，没有 context_window
        # 字段，直接传 real_context_window 恒回落 128k。先查模型注册表。
        from openprogram.models.providers.catalog.models import get_model
        ref = getattr(agent, "model", None)
        model = (get_model(getattr(ref, "provider", "") or "",
                           getattr(ref, "id", "") or "")
                 if ref is not None else None)
        ctx_window = real_context_window(model) if model else 200_000

        sys_prompt = ""
        try:
            sys_prompt = build_system_prompt(agent)
        except Exception:
            # Estimate only; counts the system prompt as empty.
            _log.debug("system prompt unavailable for context estimate",
                       exc_info=True)
        sys_tokens = estimate_message_tokens({"role": "system", "content": sys_prompt}) if sys_prompt else 0

        history: list[dict] = []
        store = _store_var.get(None)
        if store and hasattr(store, "get_messages"):
            try:
                history = store.get_messages(session_id) or []
            except Exception:
                # Estimate only; counts the history as empty.
                _log.debug("history unavailable for context estimate of %s",
                           session_id, exc_info=True)
        hist_tokens = 0
        for msg in history:
            try:
                hist_tokens += estimate_message_tokens(msg)
            except Exception:
                hist_tokens += 50

        tools = []
        try:
            from openprogram.programs import agent_tools
            tools = agent_tools()
        except Exception:
            # Estimate only; counts the tool list as empty.
            _log.debug("tool list unavailable for context estimate",
                       exc_info=True)
        tools_tokens = default_allocator._estimate_tools(tools)

        output_reserve = 16_384
        total_used = sys_tokens + hist_tokens + tools_tokens
        free = max(0, ctx_window - total_used - output_reserve)
        pct = (total_used + output_reserve) / ctx_window * 100 if ctx_window > 0 else 0

        def _fmt(n: int) -> str:
            if n >= 1000:
                return f"{n / 1000:.1f}k"
            return str(n)

        used = f"{_fmt(total_used + output_reserve)}/{_fmt(ctx_window)}"
        console.print(tr(f"\n[bold]Context Usage: {used} tokens ({pct:.1f}%)[/]\n", f"\n[bold]上下文用量：{used} token（{pct:.1f}%）[/]\n"))
        unit = tr("tokens", "token")
        for style, label, count in (
                ("cyan", tr("System prompt:", "系统提示词："), sys_tokens),
                ("cyan", tr("Tools schema:", "工具定义："), tools_tokens),
                ("cyan", tr("History:", "对话历史："), hist_tokens),
                ("cyan", tr("Output reserve:", "预留给输出："), output_reserve),
                ("dim", tr("Free space:", "可用空间："), free)):
            console.print(f"  [{style}]{label}[/]{' ' * (17 - cells(label))}{_fmt(count):>8} {unit}  ({count / ctx_window * 100:.1f}%)")

        if pct > 60:
            console.print(tr("\n  [yellow]Tip: consider /compact to free space[/]", "\n  [yellow]提示：可以用 /compact 腾出空间[/]"))
        console.print()

    except Exception as e:
        console.print(tr(f"[red]Failed to compute context: {e}[/]", f"[red]无法计算上下文用量：{e}[/]"))
    return False


_NO_SNAPSHOT = {
    "no_git": ("Snapshots need Git, and none was found on this computer.", "快照需要 Git，但这台电脑上没有找到。"),
    "disk_full": ("Snapshots need free disk space of twice the project's size.", "快照需要项目两倍大小的磁盘剩余空间，现在不够。"),
    "no_folder": ("The project folder could not be read for a snapshot.", "无法读取项目文件夹，没有建立快照。"),
    "off": ("Snapshots are switched off (openprogram config set execution.file_snapshots snapshots).",
            "快照已关闭（用 openprogram config set execution.file_snapshots snapshots 打开）。"),
    "home": ("This conversation has no project, so its folder gets no snapshots.", "这个对话没有项目，所以它的文件夹没有快照。"),
    "first_copy": ("The first snapshot of this project was not complete yet.", "当时这个项目的第一份快照还没有完成。"),
}
_SNAPSHOT_FAILED = ("A snapshot of the project failed.", "有一次项目快照没有成功。")


def _rewind_facts(plan: dict) -> list[str]:
    """What is in the way of a file, why there were no snapshots and who else worked in the folder: a line for each."""
    kinds = {"link": ("a link", "一个链接"), "file": ("a file", "一个文件")}
    lines = []
    for row in [*(plan.get("skipped") or []), *(plan.get("observed") or [])]:
        if row.get("reason") == "in_the_way":
            kind, kind_zh = kinds.get(row.get("blocker_kind"), ("a folder", "一个文件夹"))
            lines.append(tr(f"{row['path']}: {kind} is now at {row.get('blocker')}. Move or rename it, then rewind again.",
                            f"{row['path']}：{row.get('blocker')} 现在是{kind_zh}。移走它或给它改名，然后重新回退。"))
    if reasons := plan.get("no_snapshots"):
        limits = plan["snapshot_limits"]
        large = (f"The project has more than {limits['files']:,} files or {limits['bytes'] >> 30} GB, "
                 "too many for snapshots.",
                 f"项目超过 {limits['files']:,} 个文件或 {limits['bytes'] >> 30} GB，超出快照的上限。")
        lines += [tr(*(large if reason == "too_large" else _NO_SNAPSHOT.get(reason, _SNAPSHOT_FAILED))) for reason in reasons]
        lines.append(tr(f"Of what commands and other tools changed, only files up to {limits['scanned_bytes'] >> 10} KB "
                        "have a copy, 64 for each command.",
                        f"命令和其他工具改动的文件里，只有不超过 {limits['scanned_bytes'] >> 10} KB 的有副本，每条命令最多 64 个。"))
    if left_out := plan.get("snapshot_left_out"):
        lines.append(tr(f"Changes in {', '.join(left_out)} are not listed: large folders that Git ignores are left out "
                        "of the project's snapshots.", f"未列出 {', '.join(left_out)} 的改动。项目快照不包含 Git 忽略的大型文件夹。"))
    if beside := plan.get("beside"):
        untitled, unnamed = tr("Untitled", "无标题"), tr("one that is private or deleted", "一个私密或已删除的对话")
        titles = [one["title"] or untitled if one["session_id"] else "" for one in beside]
        names = tr(", ", "、").join(tr(f'"{title}"', f"“{title}”") if title else unnamed for title in titles)
        lines.append(tr(f"Other conversations worked in this folder at the same time: {names}. "
                        "Some of these changes can be theirs.",
                        f"同一时间有其他对话在这个文件夹里工作：{names}。其中一些改动可能是它们做的。"))
    return lines


def _handle_rewind(args: list[str], console, session_id: str) -> bool:
    """Roll back code + conversation to a chosen point (Claude Code /rewind style)."""
    if not session_id:
        return _no_session(console)
    try:
        from openprogram.runtime.conversation.rewinds.rewind import (
            list_rewind_points,
            plan_rewind,
            rewind_to,
        )
        points = list_rewind_points(session_id)
        if not points:
            console.print(tr("[dim]No rewind points available.[/]", "[dim]没有可以回退到的位置。[/]"))
            return False

        if args:
            try:
                pick = int(args[0])
            except ValueError:
                console.print(tr(f"[yellow]Invalid number: {args[0]}[/]", f"[yellow]编号无效：{args[0]}[/]"))
                return False
        else:
            console.print(tr("[bold]Rewind[/]  Select a restore point:\n", "[bold]回退[/]  选择要回到的位置：\n"))
            for i, p in enumerate(points, 1):
                files_str = ""
                if p["files_affected"]:
                    count = len(p["files_affected"])
                    files_str = tr(f"  [dim]({count} file(s))[/]", f"  [dim]（{count} 个文件）[/]")
                console.print(
                    f"  [cyan]{i:>2}.[/] {p['summary']}{files_str}"
                )
            console.print(
                tr(f"\n[dim]Enter a number (1-{len(points)}) or press Enter to cancel:[/]",
                   f"\n[dim]用 /rewind <编号> 选择（1-{len(points)}）。[/]")
            )
            return False

        if pick < 1 or pick > len(points):
            console.print(tr(f"[yellow]Out of range (1-{len(points)})[/]", f"[yellow]没有这个编号（1-{len(points)}）[/]"))
            return False

        target = points[pick - 1]
        plan = plan_rewind(session_id, target["msg_id"])
        if plan.get("status") != "ready":
            console.print(tr(f"[red]Rewind blocked: {plan.get('error')}[/]", f"[red]不能回退：{said(plan['error'])}[/]"))
            return False
        console.print(tr("[bold]Rewind plan:[/] ", "[bold]回退计划：[/]") + target["summary"])
        turns, files = plan["turns_reverted"], len(plan["files"])
        console.print(tr(f"[dim]{turns} turn(s), {files} file(s)[/]", f"[dim]{turns} 轮，{files} 个文件[/]"))
        left = [row for row in plan.get("observed") or [] if not row.get("selected")]
        if left:
            console.print(
                tr("[dim]Changed while a command ran, so left as they are "
                   "(the app's Rewind dialog can put them back):[/]",
                   "[dim]以下文件在命令运行期间改动，保持不变（可以在 App 的回退对话框中恢复）：[/]")
            )
            for row in left:
                console.print(f"  [dim]{row['path']}[/]")
        gaps = plan.get("shell_gaps") or []
        if "third_party_agent" in gaps:
            console.print(tr("[dim]A third-party agent worked on another machine. Files it changed there are not restored.[/]",
                             "[dim]第三方 Agent 在另一台机器上运行过。它在那里改过的文件不会恢复。[/]"))
        if "other_machine" in gaps:
            console.print(tr("[dim]Commands ran on another machine. Files they changed there are not restored.[/]",
                             "[dim]有命令在另一台机器上运行过。它们在那里改过的文件不会恢复。[/]"))
        if set(gaps) & {"background", "scan_limit"}:
            console.print(tr("[dim]Commands may have changed other files that were not recorded.[/]",
                             "[dim]命令可能还改过其他没有记录的文件。[/]"))
        for line in _rewind_facts(plan):
            console.print(line, style="dim", markup=False)
        confirmed = len(args) > 1 and args[1].lower() == "confirm"
        if not confirmed:
            command = f"/rewind {pick} confirm {plan['plan_hash']} {plan['idempotency_key']}"
            console.print(tr(f"[dim]Run {command} to apply this exact plan.[/]", f"[dim]执行此计划：{command}[/]"))
            return False
        if len(args) < 4:
            console.print(
                tr("[red]Confirm requires the plan_hash and idempotency_key "
                   "printed by the preview.[/]",
                   "[red]确认时需要预览中显示的 plan_hash 和 idempotency_key。[/]")
            )
            return False
        confirmed_hash, confirmed_key = args[2], args[3]
        if confirmed_hash != plan["plan_hash"]:
            console.print(tr("[red]Rewind blocked: stale_plan[/]", "[red]不能回退：计划已过期（stale_plan）[/]"))
            return False

        result = rewind_to(
            session_id,
            target["msg_id"],
            idempotency_key=confirmed_key,
            expected_plan_hash=confirmed_hash,
        )
        if result.get("status") != "committed":
            for err in result["errors"]:
                console.print(tr(f"[red]Rewind blocked: {err}[/]", f"[red]不能回退：{said(err)}[/]"))
            return False
        restored = result.get("total_restored_paths") or []
        n = result.get("turns_reverted", 0)
        console.print(tr(f"[bold green]Rewound {n} turn(s).[/] Restored {len(restored)} file(s).",
                         f"[bold green]已回退 {n} 轮。[/]恢复了 {len(restored)} 个文件。"))
        for p in restored:
            console.print(f"  [dim]{p}[/]")
    except Exception as e:
        console.print(tr(f"[red]Rewind error: {type(e).__name__}: {e}[/]", f"[red]回退出错：{type(e).__name__}: {said(e)}[/]"))
    return False


# --- Sandbox toggle --------------------------------------------------------

def _handle_sandbox(console) -> bool:
    from openprogram.host.sandbox import command_sandbox_reason, is_enabled, limits_writing_only, set_mode
    current = is_enabled()
    reason = command_sandbox_reason()
    if not current and reason:
        console.print(tr(f"[yellow]System sandbox not available.[/]  ({reason})", f"[yellow]系统沙箱不可用。[/]（{said(reason)}）"))
        return False
    # Persisted, not held on this thread's context: the flag has to reach
    # background threads and spawned subprocesses too.
    set_mode(not current)
    console.print(tr("[bold]Sandbox:[/] ", "[bold]沙箱：[/]") + (tr("OFF", "关") if current else tr("ON", "开")))
    if not current:
        console.print(tr("[dim]Commands write only in the working directory and a temporary folder; "
                         "reading and the network are not limited.[/]",
                         "[dim]命令只能写入工作目录和一个临时文件夹；读取和网络不受限制。[/]") if limits_writing_only() else
                      tr("[dim]Bash writes confined to the working directory; "
                         "credential paths unreadable; no network.[/]",
                         "[dim]bash 只能写入工作目录，不能读取凭据路径，不能访问网络。[/]"))
    return False


# --- Channel attach / detach / login --------------------------------------

def _handle_login(args: list[str], console, agent) -> bool:
    """Create a channel account if needed, prompt for credentials
    (QR for WeChat; token paste for the rest), and wire inbound
    messages from it to the current agent.
    """
    positional, flags = _parse_kv_args(args)
    if not positional:
        console.print(tr("[yellow]Usage: /login <channel> [--id X][/]  channels: ", "[yellow]用法：/login <渠道> [--id X][/]  渠道：")
                      + ", ".join(_VALID_CHANNELS))
        return False
    channel = positional[0]
    if channel not in _VALID_CHANNELS:
        return _unknown_channel(console, channel)
    account_id = flags.get("id", "default")

    try:
        from openprogram.interfaces.channels import accounts as _accts
        from openprogram.interfaces.channels import bindings as _bindings
        from openprogram.operations.worker import current_worker_pid, spawn_detached
    except Exception as e:  # noqa: BLE001
        console.print(tr(f"[red]channel modules missing: {e}[/]", f"[red]缺少渠道模块：{e}[/]"))
        return False

    if _accts.get(channel, account_id) is None:
        _accts.create(channel, account_id)
        console.print(tr(f"[dim]Created {channel}:{account_id}[/]", f"[dim]已创建 {channel}:{account_id}[/]"))

    if channel == "wechat":
        from openprogram.interfaces.channels.implementations.wechat import login_account
        console.print(
            tr(f"[cyan]Opening WeChat QR for account `{account_id}`. "
               "Scan with your phone's WeChat and confirm on the device.[/]",
               f"[cyan]正在打开账号 `{account_id}` 的微信二维码。请用手机微信扫描，并在手机上确认。[/]")
        )
        creds = login_account(account_id)
        if not creds:
            console.print(tr("[red]WeChat login cancelled / failed.[/]", "[red]微信登录已取消或失败。[/]"))
            return False
    else:
        from openprogram.interfaces.cli.terminal import read_secret
        if channel == "slack":
            bot = read_secret(tr("Slack bot token (xoxb-...): ", "Slack Bot Token（xoxb-...）："))
            app = read_secret(tr("Slack app-level token (xapp-...): ", "Slack App-Level Token（xapp-...）："))
            patch: dict = {}
            if bot:
                patch["bot_token"] = bot
            if app:
                patch["app_token"] = app
            if not patch:
                console.print(tr("[yellow]No token entered.[/]", "[yellow]没有输入 token。[/]"))
                return False
            _accts.update_credentials(channel, account_id, patch)
        elif channel == "feishu":
            app_id = read_secret(tr("Feishu / Lark App ID (cli_...): ", "飞书 / Lark App ID（cli_...）："))
            app_secret = read_secret(tr("Feishu / Lark App Secret: ", "飞书 / Lark App Secret："))
            patch = {}
            if app_id:
                patch["app_id"] = app_id
            if app_secret:
                patch["app_secret"] = app_secret
            if not patch:
                console.print(tr("[yellow]No credentials entered.[/]", "[yellow]没有输入凭据。[/]"))
                return False
            _accts.update_credentials(channel, account_id, patch)
        elif channel == "dingtalk":
            app_key = read_secret(tr("DingTalk AppKey: ", "钉钉 AppKey："))
            app_secret = read_secret(tr("DingTalk AppSecret: ", "钉钉 AppSecret："))
            patch = {}
            if app_key:
                patch["app_key"] = app_key
            if app_secret:
                patch["app_secret"] = app_secret
            if not patch:
                console.print(tr("[yellow]No credentials entered.[/]", "[yellow]没有输入凭据。[/]"))
                return False
            _accts.update_credentials(channel, account_id, patch)
        else:
            label = {"telegram": "Telegram", "discord": "Discord"}[channel]
            tok = read_secret(tr(f"{label} bot token: ", f"{label} Bot Token："))
            if not tok:
                console.print(tr("[yellow]No token entered.[/]", "[yellow]没有输入 token。[/]"))
                return False
            _accts.update_credentials(channel, account_id, {"bot_token": tok})
        console.print(tr(f"[green]{channel}:{account_id} credentials saved.[/]", f"[green]{channel}:{account_id} 的凭据已保存。[/]"))

    if agent is not None:
        already = any(
            b["agent_id"] == agent.id
            and b["match"].get("channel") == channel
            and b["match"].get("account_id") in (None, account_id)
            for b in _bindings.list_for_agent(agent.id)
        )
        if not already:
            _bindings.add(agent.id, {
                "channel": channel, "account_id": account_id,
            })
            console.print(
                tr(f"[dim]Bound {channel}:{account_id} → agent {agent.id}.[/]",
                   f"[dim]已绑定 {channel}:{account_id} → Agent {agent.id}。[/]")
            )

    if current_worker_pid() is None:
        console.print(tr("[dim]Starting channels worker...[/]", "[dim]正在启动渠道 worker...[/]"))
        spawn_detached()
    else:
        console.print(tr("[dim]Channels worker already running.[/]", "[dim]渠道 worker 已在运行。[/]"))
    receiver = agent.id if agent else "?"
    console.print(tr(
        f"[green]Done.[/] Messages from {channel}:{account_id} "
        f"will flow into agent {receiver}. "
        f"Use /attach {channel} <peer_id> to pin a specific peer "
        f"to THIS session.",
        f"[green]完成。[/]来自 {channel}:{account_id} 的消息会交给 Agent {receiver}。"
        f"用 /attach {channel} <peer_id> 可以把某个对端固定到当前对话。",
    ))
    return False


def _unknown_channel(console, channel: str) -> bool:
    console.print(tr(f"[yellow]Unknown channel {channel!r}.[/]", f"[yellow]没有渠道 {channel!r}。[/]"))
    return False


def _handle_model(args: list[str], console, agent) -> bool:
    """``/model`` lists every enabled model; ``/model <id>`` switches."""
    from openprogram.models import listing as mc
    from openprogram.runtime.agent_registry import manager as _A
    from openprogram.runtime.agent_registry import runtime_registry as _R
    from openprogram.models.auto_ref import AUTO, AUTO_REF
    enabled = mc.list_enabled_models()
    if not args:
        if not enabled:
            console.print(
                tr("[yellow]No enabled models. Run "
                   "`openprogram providers setup` and pick at least one.[/]",
                   "[yellow]没有启用的模型。请运行 `openprogram providers setup`，至少选择一个。[/]")
            )
            return False
        cur = ""
        if agent is not None:
            provider, model_id = _R._model_for(agent)
            if provider and model_id:
                cur = f"{provider}/{model_id}"
        console.print(tr("[bold]Current model[/]: ", "[bold]当前模型[/]：") + f"[cyan]{cur or tr('(none)', '（无）')}[/]")
        console.print(
            tr("[bold]Available[/] (use [cyan]/model <id>[/] to switch):", "[bold]可用的模型[/]（用 [cyan]/model <id>[/] 切换）：")
        )
        current = tr(" ← current", " ← 当前")
        if enabled:
            console.print(f"  [cyan]{'auto':42}[/]  [dim]{tr('one of them is picked for each message', '为每条消息选用其中一个')}[/]"
                          f"{current if cur == AUTO_REF else ''}")
        for m in enabled:
            full = f"{m['provider']}/{m['id']}"
            tag = current if full == cur else ""
            name = m.get("name") or m["id"]
            console.print(f"  [cyan]{full:42}[/]  [dim]{name}[/]{tag}")
        return False

    target = args[0].strip()
    if target.lower() in (AUTO, AUTO_REF) and enabled:
        enabled = [{"provider": AUTO, "id": AUTO}]
        target = AUTO_REF
    matches = [m for m in enabled
               if f"{m['provider']}/{m['id']}" == target]
    if not matches:
        matches = [m for m in enabled if m["id"] == target]
    if not matches:
        console.print(tr(f"[yellow]No enabled model matches {target!r}.[/]", f"[yellow]没有与 {target!r} 匹配的已启用模型。[/]"))
        return False
    if len(matches) > 1:
        names = ", ".join(m["provider"] + "/" + m["id"] for m in matches)
        console.print(tr(f"[yellow]{target!r} is ambiguous: {names}. Use the full provider/id form.[/]",
                         f"[yellow]{target!r} 对应多个模型：{names}。请写完整的 provider/id。[/]"))
        return False
    m = matches[0]
    if agent is None:
        console.print(tr("[yellow]No active agent.[/]", "[yellow]当前没有 Agent。[/]"))
        return False
    from openprogram.models.providers.catalog.last_used import record_last_used_model
    record_last_used_model(m["provider"], m["id"])
    if agent.model.provider and agent.model.id:
        # An Agent with a model of its own keeps running on its pick.
        _A.update(agent.id, {"model": {"provider": m["provider"], "id": m["id"]}})
    _R.invalidate(agent.id)
    console.print(
        f"[green]Agent[/] [cyan]{agent.id}[/]" + tr(": model = ", "：模型 = ") +
        f"[bold]{m['provider']}/{m['id']}[/]"
    )
    return False


def _handle_agent_switch(args: list[str], console, agent) -> bool:
    """``/agent`` lists agents; ``/agent <id>`` sets the default."""
    from openprogram.runtime.agent_registry import manager as _A
    if not args:
        rows = _A.list_all()
        if not rows:
            console.print(
                tr("[yellow]No agents. `openprogram agents add main`.[/]",
                   "[yellow]还没有 Agent。用 `openprogram agents add main` 添加。[/]")
            )
            return False
        cur = agent.id if agent else ""
        console.print(tr("[bold]Agents[/]:", "[bold]Agent[/]："))
        for a in rows:
            tag = tr(" ← current", " ← 当前") if a.id == cur else (
                tr("  [dim](default)[/]", "  [dim]（默认）[/]") if a.default else ""
            )
            pm = (f"{a.model.provider}/{a.model.id}"
                  if a.model.provider else tr("no model", "没有模型"))
            console.print(
                f"  [cyan]{a.id:14}[/]  [dim]{pm}[/]{tag}"
            )
        console.print(
            tr("[dim]To switch: type[/] [cyan]/agent <id>[/]  [dim](TUI: Ctrl+A also cycles)[/]",
               "[dim]切换：输入[/] [cyan]/agent <id>[/]  [dim]（终端界面中也可按 Ctrl+A 依次切换）[/]")
        )
        return False
    target = args[0].strip()
    if _A.get(target) is None:
        console.print(tr(f"[yellow]No agent {target!r}.[/]", f"[yellow]没有 Agent {target!r}。[/]"))
        return False
    _A.set_default(target)
    console.print(tr(
        f"[green]Default agent set to[/] [cyan]{target}[/]. "
        "[dim](Open a new REPL or use /new for the change to take "
        "effect — current REPL keeps its session bound to the old "
        "agent.)[/]",
        f"[green]默认 Agent 已设为[/] [cyan]{target}[/]。"
        "[dim]（当前对话仍使用原来的 Agent，重新打开聊天或用 /new 后生效。）[/]",
    ))
    return False


def _handle_new_session(console) -> bool:
    """REPL-only stub. The TUI overrides this via Ctrl+N."""
    console.print(
        tr("[yellow]/new applies in the TUI. "
           "In the Rich REPL, exit and relaunch (or use Ctrl+N inside "
           "the TUI) to start a fresh session.[/]",
           "[yellow]/new 用于终端界面（也可在那里按 Ctrl+N）。在纯文本聊天中，请退出后重新启动来开始新对话。[/]")
    )
    return False


def _handle_copy(console, agent, session_id: str) -> bool:
    """Copy the last assistant message to the system clipboard."""
    from openprogram.interfaces.server import persistence as _persist
    if not (agent and session_id):
        return _no_session(console)
    data = _persist.load_session(agent.id, session_id)
    if not data:
        console.print(tr("[yellow]Session has no messages yet.[/]", "[yellow]对话还没有消息。[/]"))
        return False
    last_assistant = next(
        (m for m in reversed(data.get("messages") or [])
         if m.get("role") == "assistant"),
        None,
    )
    if last_assistant is None:
        console.print(tr("[yellow]No assistant reply to copy yet.[/]", "[yellow]还没有可以复制的回复。[/]"))
        return False
    text = last_assistant.get("content") or ""
    from openprogram.host._platform import clipboard
    if clipboard.copy(text):
        console.print(tr(f"[green]Copied {len(text)} chars to clipboard.[/]", f"[green]已将 {len(text)} 个字符复制到剪贴板。[/]"))
    else:
        reason = clipboard.support()["reason"] or tr("The clipboard tool refused the text.", "剪贴板程序没有接受这段文字。")
        console.print(tr(f"[dim]{reason} Printing instead:[/]", f"[dim]{reason} 改为在这里显示：[/]"))
        console.print(text, markup=False)
    return False


def _handle_attach(args: list[str], console, agent, session_id: str) -> bool:
    positional, flags = _parse_kv_args(args)
    if not session_id or agent is None:
        console.print(tr("[yellow]No active session — can't attach.[/]", "[yellow]当前没有对话，无法绑定。[/]"))
        return False
    channels = ", ".join(_VALID_CHANNELS)
    if len(positional) < 2:
        console.print(tr(
            "[yellow]Usage: /attach <channel> <peer_id> "
            "[--account X] [--kind direct|group|channel][/]\n"
            f"  channels: {channels}",
            "[yellow]用法：/attach <渠道> <peer_id> "
            "[--account X] [--kind direct|group|channel][/]\n"
            f"  渠道：{channels}",
        ))
        return False
    channel, peer = positional[0], positional[1]
    if channel not in _VALID_CHANNELS:
        console.print(tr(f"[yellow]Unknown channel {channel!r}. One of: {channels}.[/]",
                         f"[yellow]没有渠道 {channel!r}。可选：{channels}。[/]"))
        return False
    account_id = flags.get("account", "default")
    peer_kind = flags.get("kind", "direct")

    try:
        from openprogram.runtime.agent_registry import session_aliases as _sa
        from openprogram.operations.worker import current_worker_pid, spawn_detached
        _row, replaced = _sa.attach(
            channel=channel, account_id=account_id,
            peer_kind=peer_kind, peer_id=peer,
            agent_id=agent.id, session_id=session_id,
        )
        address = f"{channel}:{account_id}:{peer_kind}:{peer}"
        console.print(tr(f"[green]Attached[/] {address} → session {session_id}", f"[green]已绑定[/] {address} → 对话 {session_id}"))
        if replaced is not None:
            console.print(tr(f"[yellow]Replaced[/] previous binding {address} → session {replaced.get('session_id')}",
                             f"[yellow]已替换[/]原来的绑定 {address} → 对话 {replaced.get('session_id')}"))
        if current_worker_pid() is None:
            console.print(tr("[dim]Starting channels worker in the background so inbound messages can arrive...[/]",
                             "[dim]正在后台启动渠道 worker，以便接收消息...[/]"))
            spawn_detached()
        return False
    except Exception as e:  # noqa: BLE001
        console.print(tr("[red]Attach failed:[/] ", "[red]绑定失败：[/]") + f"{type(e).__name__}: {e}")
        return False


def _handle_detach(args: list[str], console) -> bool:
    positional, flags = _parse_kv_args(args)
    if len(positional) < 2:
        console.print(
            tr("[yellow]Usage: /detach <channel> <peer_id> "
               "[--account X] [--kind direct|group|channel][/]",
               "[yellow]用法：/detach <渠道> <peer_id> "
               "[--account X] [--kind direct|group|channel][/]")
        )
        return False
    channel, peer = positional[0], positional[1]
    if channel not in _VALID_CHANNELS:
        return _unknown_channel(console, channel)
    account_id = flags.get("account", "default")
    peer_kind = flags.get("kind", "direct")
    from openprogram.runtime.agent_registry import session_aliases as _sa
    removed = _sa.detach(
        channel=channel, account_id=account_id,
        peer_kind=peer_kind, peer_id=peer,
    )
    if removed:
        console.print(tr("[green]Detached[/] ", "[green]已解除绑定[/] ") + f"{channel}:{account_id}:{peer_kind}:{peer}")
    else:
        console.print(tr("[yellow]No matching alias.[/]", "[yellow]没有匹配的绑定。[/]"))
    return False


def _handle_mcp(args: list[str], console) -> bool:
    """Dispatch /mcp [verb] inside the TUI/REPL.

    Verbs reuse the CLI implementations (which HTTP-hit the running
    worker), so behaviour matches `openprogram mcp ...` exactly.
    """
    from openprogram.interfaces.cli.commands.capabilities.mcp import (
        _cmd_mcp_list, _cmd_mcp_show, _cmd_mcp_restart,
        _cmd_mcp_enable, _cmd_mcp_disable, _cmd_mcp_rm,
        _cmd_mcp_services, _cmd_mcp_connect, _cmd_mcp_signin, _cmd_mcp_finish, _cmd_mcp_cancel,
    )
    verb = args[0].lower() if args else "list"
    rest = args[1:]
    if verb == "list":
        _cmd_mcp_list()
        return False
    if verb == "show" and rest:
        _cmd_mcp_show(rest[0])
        return False
    if verb == "restart" and rest:
        _cmd_mcp_restart(rest[0])
        return False
    if verb == "enable" and rest:
        _cmd_mcp_enable(rest[0])
        return False
    if verb == "disable" and rest:
        _cmd_mcp_disable(rest[0])
        return False
    if verb == "rm" and rest:
        _cmd_mcp_rm(rest[0])
        return False
    if verb == "services" or (verb == "connect" and not rest):
        _cmd_mcp_services()
        return False
    if verb == "connect":
        _cmd_mcp_connect(rest[0])
        return False
    if verb == "signin" and rest:
        _cmd_mcp_signin(rest[0])
        return False
    if verb == "finish" and rest:
        _cmd_mcp_finish(rest[0])
        return False
    if verb == "cancel" and rest:
        _cmd_mcp_cancel(rest[0])
        return False
    console.print(
        tr("[yellow]Usage: /mcp [list | show <name> | restart <name> | "
           "enable <name> | disable <name> | rm <name> | services | "
           "connect <service> | signin <name> | finish <name> | cancel <name>][/]\n"
           "[dim]For add/set/test use `openprogram mcp ...` in a "
           "separate shell.[/]",
           "[yellow]用法：/mcp [list | show <名称> | restart <名称> | "
           "enable <名称> | disable <名称> | rm <名称> | services | "
           "connect <服务> | signin <名称> | finish <名称> | cancel <名称>][/]\n"
           "[dim]add、set 和 test 请在另一个终端中用 `openprogram mcp ...`。[/]")
    )
    return False


def _handle_connections(console, session_id: str) -> bool:
    if not session_id:
        return _no_session(console)
    from openprogram.runtime.agent_registry import session_aliases as _sa
    rows = _sa.list_for_session(session_id)
    if not rows:
        console.print(
            tr("[dim]No channel peers attached to this session yet. "
               "Try: /attach wechat <openid>[/]",
               "[dim]还没有渠道对端绑定到这个对话。可以试试：/attach wechat <openid>[/]")
        )
        return False
    from rich.table import Table
    tbl = Table(show_header=True, box=None, padding=(0, 2))
    tbl.add_column(tr("channel", "渠道"), style="cyan")
    tbl.add_column(tr("account", "账号"), style="dim")
    tbl.add_column(tr("peer", "对端"), style="bold")
    for r in rows:
        tbl.add_row(r["channel"], r["account_id"],
                    f"{r['peer']['kind']}:{r['peer']['id']}")
    console.print(tbl)
    return False
