"""``openprogram harnesses <verb>`` CLI commands."""
from __future__ import annotations

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table
from openprogram.interfaces.cli.commands.capabilities._words import flag, labelled, word


def _signed_in(entry: dict) -> str:
    """``unknown`` for an ACP agent that has not said it yet."""
    if entry.get("signedIn") and (entry.get("signIn") or {}).get("state") == "unknown":
        return tr("unknown", "未知")
    return tr("yes", "是") if entry.get("signedIn") else tr("no", "否")


def _how_to_sign_in(entry: dict) -> str:
    sign_in = entry.get("signIn") or {}
    if entry.get("signedIn") or not sign_in.get("command"):
        return ""
    then = tr(f", then enter {sign_in['then']}", f"，然后输入 {sign_in['then']}") if sign_in.get("then") else ""
    return tr(f"run `{sign_in['command']}`{then}", f"运行 `{sign_in['command']}`{then}")


def _harness_id(ref: str) -> str:
    """The id of the harness ``ref`` names: its id, or the name of an ACP agent, those the person added included."""
    from openprogram.runtime.harnesses import HARNESS_IDS
    from openprogram.runtime.harnesses.acp import agents
    agents.sync()
    if ref in HARNESS_IDS.values():
        return ref
    agent = agents.named(ref)
    return agent.id if agent is not None else ref


def _known(harness_id: str, *, as_json: bool) -> bool:
    from openprogram.runtime.harnesses import HARNESS_IDS
    if harness_id in HARNESS_IDS.values():
        return True
    emit_error(tr(f"Unknown harness {harness_id!r}. `openprogram harnesses list` shows the IDs.",
                  f"没有 Harness {harness_id!r}。可用的 ID 见 `openprogram harnesses list`。"), as_json=as_json)
    return False


def _machine(machine_id: str):
    """The machine of ``--machine``; None for this computer. ``MachineAgentError`` for one agents cannot run on."""
    from openprogram.runtime.harnesses.machine import asked_about
    return asked_about(machine_id=machine_id) if machine_id and machine_id != "local" else None


def _set_up(entry: dict) -> list[str]:
    """What to run for an agent that is missing or signed out on the machine of ``--machine``."""
    setup = entry.get("setup") or {}
    if not setup:
        return []
    steps = [("Connect:", "连接：", setup.get("connect"))]
    if not entry.get("installed"):
        steps.append(("Install:", "安装：", setup.get("install") or tr(f"as {setup.get('url')} says", f"按 {setup.get('url')} 的说明操作")))
    if not entry.get("signedIn"):
        then = tr(f"   (then enter {setup['then']})", f"   （然后输入 {setup['then']}）") if setup.get("then") else ""
        steps.append(("Sign in:", "登录：", setup.get("signIn") and f"{setup['signIn']}{then}"))
    return [labelled(name, chinese, command, 12) for name, chinese, command in steps if command]


def _cmd_list(*, refresh: bool = False, as_json: bool = False, machine: str = "") -> int:
    from openprogram.runtime.harnesses import models as hm

    entries = hm.list_harnesses(refresh=refresh, machine=_machine(machine))
    if as_json:
        emit_json({"harnesses": entries})
        return 0
    if not entries:
        print(tr("No external harnesses registered.", "没有登记外部 Harness。"))
        return 0
    rows = []
    for h in entries:
        status = tr("yes", "是") if h.get("installed") else tr("no", "否")
        signed = _signed_in(h) if h.get("installed") else "-"
        version = str(h.get("version") or "-")
        models_count = str(len(h.get("models") or []))
        extra = ""
        if h.get("permissionPreset"):
            extra = tr(f"preset={h['permissionPreset']}", f"权限预设：{h['permissionPreset']}")
        elif h.get("error"):
            extra = tr(f"error={h['error']}", f"错误：{h['error']}")
        elif h.get("missingEnv"):
            extra = tr(f"no value for {', '.join(h['missingEnv'])}", f"缺少环境变量的值：{'、'.join(h['missingEnv'])}")
        elif h.get("setup") or _how_to_sign_in(h):
            extra = f"openprogram harnesses show {h.get('id')}{f' --machine {machine}' if machine else ''}"
        rows.append([str(h.get("id", "")), str(h.get("label", "")), status, signed, version, models_count, extra])
    print(format_table(["id", tr("label", "名称"), tr("installed", "已安装"), tr("signed_in", "已登录"), tr("version", "版本"),
                        tr("models", "模型数"), tr("info", "说明")], rows))
    return 0


def _cmd_show(harness_id: str, *, refresh: bool = False, as_json: bool = False, machine: str = "") -> int:
    from openprogram.runtime.harnesses import models as hm

    if not _known(harness_id, as_json=as_json):
        return 1
    entry = hm.read_harness(harness_id, refresh=refresh, machine=_machine(machine))
    if as_json:
        emit_json(entry)
        return 0
    print(labelled("ID:", "ID：", entry.get("id"), 12))
    print(labelled("Label:", "名称：", entry.get("label"), 12))
    print(labelled("Provider:", "服务商：", entry.get("provider"), 12))
    print(labelled("Installed:", "已安装：", flag(entry.get("installed")), 12))
    print(labelled("Version:", "版本：", entry.get("version") or "-", 12))
    print(labelled("Signed in:", "已登录：", _signed_in(entry), 12))
    if entry.get("setup"):
        print("\n".join(_set_up(entry)))
    elif _how_to_sign_in(entry):
        print(labelled("Sign in:", "登录方法：", _how_to_sign_in(entry), 12))
    if entry.get("missingEnv"):
        print(labelled("No value:", "缺少值：", tr(
            f"{', '.join(entry['missingEnv'])} (openprogram harnesses edit {harness_id} --env NAME=VALUE)",
            f"{'、'.join(entry['missingEnv'])}（openprogram harnesses edit {harness_id} --env 名称=值）"), 12))
    if entry.get("plan"):
        print(labelled("Plan:", "套餐：", entry.get("plan"), 12))
    if entry.get("permissionPreset"):
        print(labelled("Preset:", "权限预设：", entry.get("permissionPreset"), 12))
    if entry.get("error"):
        print(labelled("Error:", "错误：", entry.get("detail") or entry.get("error"), 12))
    print(labelled("Models:", "模型数：", len(entry.get("models") or []), 12))
    print(labelled("Agents:", "Agent 数：", len(entry.get("agents") or []), 12))
    return 0


def _cmd_models(harness_id: str, *, refresh: bool = False, as_json: bool = False, machine: str = "") -> int:
    from openprogram.runtime.harnesses import models as hm

    if not _known(harness_id, as_json=as_json):
        return 1
    entry = hm.read_harness(harness_id, refresh=refresh, machine=_machine(machine))
    models = entry.get("models") or []
    if as_json:
        emit_json({"harness": harness_id, "models": models})
        return 0
    if not models:
        print(tr(f"No models listed for {harness_id!r}.", f"{harness_id!r} 没有列出模型。"))
        return 0
    rows = [
        [
            str(m.get("id", "")),
            str(m.get("label", "")),
            tr("yes", "是") if m.get("default") else "",
            ",".join(m.get("efforts") or []),
        ]
        for m in models
    ]
    print(format_table(["id", tr("label", "名称"), tr("default", "默认"), tr("efforts", "思考强度")], rows))
    return 0


def _cmd_update(harness_id: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.harnesses import models as hm

    result = hm.update_harness(harness_id)
    if as_json:
        emit_json(result)
        return 0 if result.get("ok") else 1
    if not result.get("ok"):
        return emit_error(str(result.get("error") or tr("Harness update failed", "Harness 更新失败")), as_json=False)
    print(tr(f"Updated harness {harness_id!r}.", f"已更新 Harness {harness_id!r}。"))
    return 0


def _cmd_check(harness_id: str, *, as_json: bool = False, machine: str = "") -> int:
    from openprogram.runtime.harnesses import models as hm

    entry = hm.check_harness(harness_id, _machine(machine))
    if not entry:
        return emit_error(tr(f"Unknown harness {harness_id!r}", f"没有 Harness {harness_id!r}"), as_json=as_json)
    if as_json:
        emit_json(entry)
        return 1 if entry.get("checkError") else 0
    if entry.get("error") in ("this_computer_only", "unreachable"):
        return emit_error(str(entry.get("detail") or tr(f"{entry.get('label')} runs on this computer only.",
                                                       f"{entry.get('label')} 只能在这台电脑上运行。")), as_json=False)
    if not entry.get("installed"):
        where = (entry.get("setup") or {}).get("machine") or tr("this computer", "这台电脑")
        from openprogram.runtime.harnesses.acp.agents import CUSTOM_PREFIX, custom_agents
        added = custom_agents().get(harness_id) if harness_id.startswith(CUSTOM_PREFIX) else None
        return emit_error("\n".join([
            tr(f"The command of {added.label}, `{added.command}`, was not found on {where}. Install it, or change the "
               f"command with `openprogram harnesses edit {harness_id} --command ...`.",
               f"在{where}上找不到 {added.label} 的命令 `{added.command}`。请安装它，或更改命令："
               f"`openprogram harnesses edit {harness_id} --command ...`。") if added is not None
            else tr(f"{entry.get('label')} is not installed on {where}.", f"{where}上没有安装 {entry.get('label')}。"),
            *_set_up(entry)]), as_json=False)
    if entry.get("checkError"):
        return emit_error(str(entry["checkError"]), as_json=False)
    models = [str(m.get("label") or m.get("id")) for m in entry.get("models") or []]
    print(tr(f"{entry.get('label')}: signed in: {_signed_in(entry)}; models: {', '.join(models) or '-'}",
             f"{entry.get('label')}：已登录：{_signed_in(entry)}；模型：{'、'.join(models) or '-'}"))
    if entry.get("setup"):
        print("\n".join(_set_up(entry)))
    elif _how_to_sign_in(entry):
        print(tr(f"To sign in, {_how_to_sign_in(entry)}, or run `openprogram harnesses sign-in {harness_id}`.",
                 f"登录方法：{_how_to_sign_in(entry)}，或运行 `openprogram harnesses sign-in {harness_id}`。"))
    return 0


#: What an entry that is not kept is refused with (``AcpAgentError.code``).
_REFUSED = {
    "bad_name": ("Give a name of at most 60 characters.", "请提供名称，最多 60 个字符。"),
    "bad_command": ("Give the command that starts the agent's ACP server, with every quotation mark closed.",
                    "请提供启动该 Agent 的 ACP 服务器的命令，引号必须成对。"),
    "bad_env": ("Write each environment variable as NAME or NAME=VALUE.", "每个环境变量写成 名称 或 名称=值。"),
    "name_taken": ("An agent of that name is already there; change it with `openprogram harnesses edit`.",
                   "已有同名的 Agent；可以用 `openprogram harnesses edit` 更改它。"),
    "no_value": ("A variable has no value: write NAME=VALUE.", "有变量没有值，请写成 名称=值。"),
    "unknown_harness": ("This agent was removed meanwhile.", "这个 Agent 已被移除。"),
}


def _variables(given: list[str]) -> dict[str, str]:
    """``--env`` as names and values. ``ValueError`` names a variable this terminal does not have."""
    import os
    values = {}
    for item in given:
        name, equals, value = item.partition("=")
        if not equals:
            if name not in os.environ:
                raise ValueError(tr(f"{name} is not set in this terminal; write {name}=VALUE.",
                                    f"当前终端没有设置 {name}，请写成 {name}=值。"))
            value = os.environ[name]
        values[name] = value
    return values


def _worker_change(method: str, agent_id: str = "", body: dict | None = None) -> tuple[int, dict] | None:
    """The change made by the running Worker, so that open windows show it at once; None without one."""
    from urllib.parse import quote

    from openprogram.interfaces.cli.commands.conversations.session_receipts import WorkerError
    from openprogram.interfaces.cli.commands.conversations.sessions import _try_worker_endpoint, _worker_http
    try:
        endpoint = _try_worker_endpoint()
    except WorkerError:
        return None  # it reads the config again when it next lists the agents
    if endpoint is None:
        return None
    path = "/api/harnesses/acp-agents" + (f"/{quote(agent_id, safe='')}" if agent_id else "")
    status, payload = _worker_http(endpoint, method, path, body, timeout=30)
    return (status, payload) if status and isinstance(payload, dict) else None


def _keep(agent_id: str, name: str, command: str, env: dict, verb: str, *, as_json: bool) -> int:
    """Add an agent, or change the one ``agent_id`` names, and say what was kept."""
    from openprogram.runtime.harnesses.acp.agents import AcpAgentError, add, command_text, update
    from openprogram.runtime.harnesses.acp.client import binary_path
    done = _worker_change("PUT" if agent_id else "POST", agent_id, {"name": name, "command": command, "env": env})
    if done is not None:
        status, kept = done
        if status != 200:
            code = str(kept.get("code") or kept.get("error") or tr(f"The Worker answered {status}.", f"Worker 返回 {status}。"))
            return emit_error(word(_REFUSED, code), as_json=as_json)
    else:
        try:
            agent = update(agent_id, name, command, env) if agent_id else add(name, command, env)
        except AcpAgentError as exc:
            return emit_error(word(_REFUSED, exc.code), as_json=as_json)
        if agent is None:
            return emit_error(word(_REFUSED, "unknown_harness"), as_json=as_json)
        kept = {"id": agent.id, "name": agent.label, "command": [agent.command, *agent.args],
                "env": [variable for variable, _ in agent.env], "installed": binary_path(agent) is not None}
    if as_json:
        emit_json({key: kept.get(key) for key in ("id", "name", "command", "env", "installed")})
        return 0
    print(tr(f"{verb} {kept['name']} ({kept['id']}): {command_text(kept['command'])}",
             f"{verb} {kept['name']}（{kept['id']}）：{command_text(kept['command'])}"))
    print(tr(f"See whether it is signed in with `openprogram harnesses check {kept['id']}`.",
             f"查看是否已登录：`openprogram harnesses check {kept['id']}`。") if kept.get("installed")
          else tr(f"`{kept['command'][0]}` was not found on this computer yet.", f"这台电脑上还找不到 `{kept['command'][0]}`。"))
    return 0


def _cmd_add(name: str, command: str, env: list[str], *, as_json: bool = False) -> int:
    try:
        values = _variables(env)
    except ValueError as exc:
        return emit_error(str(exc), as_json=as_json)
    return _keep("", name, command, values, tr("Added", "已添加"), as_json=as_json)


def _cmd_edit(args, *, as_json: bool = False) -> int:
    from openprogram.runtime.harnesses.acp.agents import custom_agents, entered_command
    agent = custom_agents().get(args.harness_id)
    if agent is None:
        return emit_error(tr(f"{args.harness_id!r} is not an agent you added.", f"{args.harness_id!r} 不是你添加的 Agent。"), as_json=as_json)
    try:
        env = {**{name: None for name, _ in agent.env}, **_variables(args.env)}
    except ValueError as exc:
        return emit_error(str(exc), as_json=as_json)
    for name in args.unset:
        env.pop(name, None)
    # A variable whose value was lost stays named until it gets one or is dropped.
    lost = [name for name in agent.missing_env if name not in env and name not in args.unset]
    if lost:
        return emit_error(tr(f"{', '.join(lost)} has no value on this computer: add --env {lost[0]}=VALUE, or --unset {lost[0]}.",
                             f"{'、'.join(lost)} 在这台电脑上没有值：请添加 --env {lost[0]}=值，或 --unset {lost[0]}。"), as_json=as_json)
    return _keep(agent.id, args.name or agent.label, args.command_line or entered_command(agent), env, tr("Changed", "已更改"),
                 as_json=as_json)


def _cmd_remove(harness_id: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.harnesses.acp.agents import CUSTOM_PREFIX, remove
    done = _worker_change("DELETE", harness_id) if harness_id.startswith(CUSTOM_PREFIX) else None
    if not (done[0] == 200 if done is not None else remove(harness_id)):
        return emit_error(tr(f"{harness_id!r} is not an agent you added.", f"{harness_id!r} 不是你添加的 Agent。"), as_json=as_json)
    if as_json:
        emit_json({"id": harness_id, "removed": True})
    else:
        print(tr(f"Removed {harness_id}. The agent's own files and sessions stay on this computer.",
                 f"已移除 {harness_id}。该 Agent 自己的文件和对话仍保留在这台电脑上。"))
    return 0


def _sign_in_acp(agent, *, as_json: bool) -> int:
    """Run the agent's own sign-in in this terminal, then ask the agent."""
    import os
    import subprocess

    from openprogram.runtime.harnesses.acp import client
    from openprogram.runtime.harnesses.codex.client import AppServerError
    if not agent.sign_in_command:
        error = client.check(agent.id).get("error")  # an added agent names its sign-in when asked
        if error:
            return emit_error(error, as_json=as_json)
    try:
        argv, env = client.sign_in_argv(agent)
    except AppServerError as exc:
        return emit_error(said(exc), as_json=as_json)
    if agent.sign_in_then and not as_json:
        print(tr(f"Enter {agent.sign_in_then} once {agent.label} has started; leave it when you are signed in.",
                 f"{agent.label} 启动后请输入 {agent.sign_in_then}，登录完成后退出它。"))
    code = subprocess.run(argv, env={**os.environ, **env}, check=False).returncode
    if code:
        return emit_error(tr(f"{agent.label} ended its sign-in with exit code {code}.", f"{agent.label} 的登录已结束，退出码为 {code}。"),
                          as_json=as_json)
    return _cmd_check(agent.id, as_json=as_json)


def _cmd_sign_in(harness_id: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.harnesses.acp.agents import find
    agent = find(harness_id)
    if agent is not None:
        return _sign_in_acp(agent, as_json=as_json)
    if harness_id != "claude-code":
        return emit_error(
            tr(f"Sign-in via CLI is only supported for 'claude-code' and the ACP agents (got {harness_id!r})",
               f"命令行登录只支持 'claude-code' 和 ACP Agent（当前为 {harness_id!r}）"),
            as_json=as_json,
        )
    from openprogram.runtime.harnesses.claude_code.sign_in import sign_in

    err = sign_in()
    ok = err is None
    if as_json:
        emit_json({"harness": harness_id, "ok": ok, **({"error": err} if err else {})})
        return 0 if ok else 1
    if not ok:
        return emit_error(str(err), as_json=False)
    print(tr("Signed in to Claude Code.", "已登录 Claude Code。"))
    return 0


def _on(args, command, *given, as_json: bool, **options) -> int:
    """``command`` for the machine of ``--machine``."""
    from openprogram.runtime.harnesses.machine import MachineAgentError
    try:
        return command(*given, as_json=as_json, machine=str(getattr(args, "machine", None) or ""), **options)
    except MachineAgentError as exc:
        return emit_error(said(exc), as_json=as_json)


def dispatch_harnesses(args, parser) -> int:
    """Run ``openprogram harnesses <verb>`` and return process exit code."""
    verb = getattr(args, "harnesses_verb", None)
    as_json = bool(getattr(args, "json", False))
    refresh = bool(getattr(args, "refresh", False))
    if getattr(args, "harness_id", None):
        args.harness_id = _harness_id(args.harness_id)
    if verb == "list":
        return _on(args, _cmd_list, refresh=refresh, as_json=as_json)
    if verb == "show":
        return _on(args, _cmd_show, args.harness_id, refresh=refresh, as_json=as_json)
    if verb == "models":
        return _on(args, _cmd_models, args.harness_id, refresh=refresh, as_json=as_json)
    if verb == "update":
        return _cmd_update(args.harness_id, as_json=as_json)
    if verb == "check":
        return _on(args, _cmd_check, args.harness_id, as_json=as_json)
    if verb == "add":
        return _cmd_add(args.name, args.command_line, args.env, as_json=as_json)
    if verb == "edit":
        return _cmd_edit(args, as_json=as_json)
    if verb == "remove":
        return _cmd_remove(args.harness_id, as_json=as_json)
    if verb == "sign-in":
        return _cmd_sign_in(args.harness_id, as_json=as_json)
    parser.print_commands()
    return 2
