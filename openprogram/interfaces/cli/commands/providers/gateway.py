"""``openprogram gateway <verb>`` CLI commands."""
from __future__ import annotations

import sys
from typing import Any

from openprogram.host._platform.language import read, said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table


def _yes(value: object) -> str:
    return tr(str(bool(value)), "是" if value else "否")


def _not_found(agent_id: str, as_json: bool) -> int:
    return emit_error(tr(f"Gateway agent {agent_id!r} not found", f"没有网关 Agent {agent_id!r}"), as_json=as_json)


def _agent_status_dict(agent) -> dict[str, Any]:
    from openprogram.models.gateway.agents import engine

    try:
        st = engine.status(agent.id)
    except Exception as exc:
        st = {"connected": False, "error": str(exc)}
    return {
        "id": agent.id,
        "name": agent.name,
        "kind": agent.kind,
        "protocol": agent.protocol,
        "connected": bool((st.get("config") or {}).get("applied")),
        **st,
    }


def _cmd_status(*, as_json: bool = False) -> int:
    from openprogram.models.gateway import status as gw_status
    from openprogram.models.gateway.agents import detected, marks

    found = detected()
    agent_rows = [_agent_status_dict(a) for a in found]
    restore_quit = marks.restore_on_quit()
    try:
        sl = gw_status.statusline()
    except Exception:
        sl = {}
    payload = {
        "restore_on_quit": restore_quit,
        "agents": agent_rows,
        "statusline": sl,
    }
    if as_json:
        emit_json(payload)
        return 0
    print(tr(f"Restore on quit: {restore_quit}", f"退出时恢复配置：{_yes(restore_quit)}"))
    print(tr(f"Detected agents: {len(agent_rows)}", f"检测到的 Agent：{len(agent_rows)} 个"))
    if agent_rows:
        print()
        print(format_table(
            ["id", tr("name", "名称"), tr("kind", "类型"), tr("connected", "已连接")],
            [[r["id"], r["name"], r["kind"], _yes(r.get("connected"))] for r in agent_rows],
        ))
    return 0


def _cmd_agents(*, include_all: bool = False, as_json: bool = False) -> int:
    from openprogram.models.gateway.agents import all_agents, detected

    agents = all_agents() if include_all else detected()
    rows = [_agent_status_dict(a) for a in agents]
    if as_json:
        emit_json({"agents": rows, "all": include_all})
        return 0
    if not rows:
        print(tr("No gateway agents found.", "没有找到网关 Agent。"))
        return 0
    print(format_table(
        ["id", tr("name", "名称"), tr("kind", "类型"), tr("protocol", "协议"), tr("connected", "已连接")],
        [[r["id"], r["name"], r["kind"], r["protocol"], _yes(r.get("connected"))] for r in rows],
    ))
    return 0


def _cmd_connect(agent_id: str, *, model: str | None = None, as_json: bool = False) -> int:
    from openprogram.models.gateway.agents import engine, find

    agent = find(agent_id)
    if agent is None:
        return _not_found(agent_id, as_json)
    from openprogram.host._platform.keychain import explicit_act
    from openprogram.models.gateway.kept_picks import kept

    values = {**kept(agent.id), **({"model": model} if model else {})}  # the agent's own choices stay
    if note := engine.sign_in_note(agent):
        print(note, file=sys.stderr)
    try:
        with explicit_act():
            res = engine.connect(agent.id, values)
    except Exception as exc:
        return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json({"agent_id": agent.id, **res})
    else:
        print(tr(f"Connected gateway agent {agent.id!r}", f"已连接网关 Agent {agent.id!r}"))
    return 0


def _cmd_disconnect(agent_id: str, *, as_json: bool = False) -> int:
    from openprogram.models.gateway.agents import cli_follow, engine, find

    agent = find(agent_id)
    if agent is None:
        return _not_found(agent_id, as_json)
    from openprogram.host._platform.keychain import explicit_act

    try:
        cli_follow.leave(agent.id)  # else the next Worker start connects it again
        with explicit_act():
            res = engine.disconnect(agent.id)
    except Exception as exc:
        return emit_error(said(exc), as_json=as_json)
    if as_json:
        emit_json({"agent_id": agent.id, **res})
    else:
        print(tr(f"Disconnected gateway agent {agent.id!r}", f"已断开网关 Agent {agent.id!r}"))
        if res.get("notice"):
            print(read(res, "notice"))
    return 0


def _cmd_disconnect_all(*, as_json: bool = False) -> int:
    from openprogram.models.gateway.agents import cli_follow, engine

    from openprogram.host._platform.keychain import explicit_act

    for desktop in cli_follow.FOLLOWERS:
        cli_follow.leave(desktop)
    with explicit_act():
        errors = engine.disconnect_all()
    if errors:
        return emit_error("; ".join(errors), as_json=as_json)
    if as_json:
        emit_json({"disconnected_all": True, "errors": []})
    else:
        print(tr("Disconnected all gateway agents.", "已断开所有网关 Agent。"))
    return 0


def _cmd_lifecycle(verb: str, *, as_json: bool = False) -> int:
    from openprogram.models.gateway.agents import lifecycle

    errors = lifecycle.rewire() if verb == "rewire" else lifecycle.resync()
    payload = {"action": verb, "errors": errors, "ok": not errors}
    if as_json:
        emit_json(payload)
        return 1 if errors else 0
    if errors:
        for err in errors:
            print(tr("[warn] ", "[警告] ") + str(err))
        return 1
    print(tr(f"Gateway {verb} complete.", "已重新写入网关配置。" if verb == "rewire" else "已重新同步网关配置和模型。"))
    return 0


def _cmd_quotas(*, kept: bool = False, as_json: bool = False) -> int:
    from openprogram.models.gateway import status as gw_status

    data = gw_status.quotas(kept=kept)
    if as_json:
        emit_json(data)
        return 0
    providers = data.get("providers") or data
    if not providers:
        print(tr("No quota data.", "没有额度数据。"))
        return 0
    if isinstance(providers, dict):
        for k, v in providers.items():
            print(f"{k}: {v}")
    else:
        emit_json(data)
    return 0


def _cmd_accounts(*, provider: str = "", as_json: bool = False) -> int:
    from openprogram.models.gateway import status as gw_status

    rows = gw_status.accounts(provider=provider or "")
    if as_json:
        emit_json({"accounts": rows})
        return 0
    if not rows:
        print(tr("No gateway accounts.", "没有网关账号。"))
        return 0
    print(format_table(
        [tr("provider", "服务商"), tr("label", "名称"), tr("status", "状态"), tr("model", "模型")],
        [
            [
                str(r.get("provider") or "-"),
                str(r.get("label") or r.get("account") or "-"),
                str(r.get("status") or r.get("state") or "-"),
                str(r.get("model") or "-"),
            ]
            for r in rows
        ],
    ))
    return 0


def _cmd_statusline(*, model: str = "", as_json: bool = False) -> int:
    from openprogram.models.gateway import status as gw_status

    data = gw_status.statusline(model=model or "")
    if as_json:
        emit_json(data)
        return 0
    for key in sorted(data):
        print(f"{key}: {data[key]}")
    return 0


def _cmd_restore_on_quit(state: str | None = None, *, as_json: bool = False) -> int:
    from openprogram.models.gateway.agents import marks

    if state is not None:
        marks.set_restore_on_quit(state == "on")
    current = marks.restore_on_quit()
    if as_json:
        emit_json({"restore_on_quit": current})
    else:
        print(f"restore_on_quit = {'on' if current else 'off'}")
    return 0


def dispatch_gateway(args, parser) -> int:
    verb = getattr(args, "gateway_verb", None)
    as_json = bool(getattr(args, "json", False))
    if verb == "status":
        return _cmd_status(as_json=as_json)
    if verb == "agents":
        return _cmd_agents(include_all=getattr(args, "all", False), as_json=as_json)
    if verb == "connect":
        return _cmd_connect(args.agent_id, model=getattr(args, "model", None), as_json=as_json)
    if verb == "disconnect":
        return _cmd_disconnect(args.agent_id, as_json=as_json)
    if verb == "disconnect-all":
        return _cmd_disconnect_all(as_json=as_json)
    if verb in ("rewire", "resync"):
        return _cmd_lifecycle(verb, as_json=as_json)
    if verb == "quotas":
        return _cmd_quotas(kept=getattr(args, "kept", False), as_json=as_json)
    if verb == "accounts":
        return _cmd_accounts(provider=getattr(args, "provider", None) or "", as_json=as_json)
    if verb == "statusline":
        return _cmd_statusline(model=getattr(args, "model", None) or "", as_json=as_json)
    if verb == "restore-on-quit":
        return _cmd_restore_on_quit(getattr(args, "state", None), as_json=as_json)
    parser.print_commands()
    return 2
