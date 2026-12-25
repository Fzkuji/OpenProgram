"""``openprogram agents <verb>`` dispatcher."""
from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Any

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table
from openprogram.state.files.text_encoding import read_text

_log = logging.getLogger(__name__)


def _dispatch_agents_verb(args, parser) -> None:
    from openprogram.runtime.agent_registry import manager as _A

    verb = getattr(args, "agents_verb", None)
    as_json = bool(getattr(args, "json", False))

    if verb == "list":
        rows = _A.list_all()
        if as_json:
            emit_json({"agents": [a.to_dict() for a in rows]})
            return
        if not rows:
            print(tr("No agents. Create one with `openprogram agents add main`.",
                     "没有 Agent。创建一个：`openprogram agents add main`。"))
            return
        table_rows = [
            [
                a.id,
                tr(str(a.default), "是" if a.default else "否"),
                f"{a.model.provider}/{a.model.id}" if a.model.provider else "-",
                str(a.thinking_effort),
            ]
            for a in rows
        ]
        print(format_table(["id", tr("default", "默认"), tr("provider/model", "服务商/模型"), tr("effort", "思考强度")], table_rows))
        return

    if verb == "add":
        try:
            a = _A.create(
                args.id,
                name=args.name,
                provider=args.provider,
                model_id=args.model,
                thinking_effort=args.effort,
                make_default=getattr(args, "default", False),
            )
        except ValueError as exc:
            sys.exit(emit_error(said(exc), as_json=as_json))
        if as_json:
            emit_json(a.to_dict())
            return
        print(tr(
            f"Created agent {a.id!r} "
            f"(provider={a.model.provider or '-'}, "
            f"model={a.model.id or '-'}, default={a.default})",
            f"已创建 Agent {a.id!r}（服务商：{a.model.provider or '-'}，"
            f"模型：{a.model.id or '-'}，默认：{'是' if a.default else '否'}）",
        ))
        return

    if verb == "update":
        patch: dict[str, Any] = {}
        if getattr(args, "name", None) is not None:
            patch["name"] = args.name
        if getattr(args, "description", None) is not None:
            patch["description"] = args.description
        if getattr(args, "effort", None) is not None:
            patch["thinking_effort"] = args.effort
        model_patch: dict[str, str] = {}
        if getattr(args, "provider", None) is not None:
            model_patch["provider"] = args.provider
        if getattr(args, "model", None) is not None:
            model_patch["id"] = args.model
        if model_patch:
            patch["model"] = model_patch
        prompt_file = getattr(args, "system_prompt_file", None)
        if prompt_file is not None:
            try:
                patch["system_prompt"] = read_text(Path(prompt_file).expanduser())
            except (OSError, UnicodeError) as exc:
                sys.exit(emit_error(tr(f"Cannot read --system-prompt-file {prompt_file!r}: {exc}",
                                       f"无法读取 --system-prompt-file {prompt_file!r}：{exc}"), as_json=as_json))
        elif getattr(args, "system_prompt", None) is not None:
            patch["system_prompt"] = args.system_prompt
        always_on = getattr(args, "always_on", None)
        if always_on is not None:
            patch["always_on"] = {"enabled": always_on == "on"}
        if not patch:
            sys.exit(emit_error(tr("Pass at least one field to update", "请至少指定一个要更新的字段"), as_json=as_json, code=2))
        try:
            updated = _A.update(args.id, patch)
        except Exception as exc:
            sys.exit(emit_error(said(exc), as_json=as_json))
        if as_json:
            emit_json(updated.to_dict())
            return
        print(tr(f"Updated agent {updated.id!r} ({updated.name or updated.id})",
                 f"已更新 Agent {updated.id!r}（{updated.name or updated.id}）"))
        return

    if verb == "duplicate":
        try:
            copy = _A.duplicate(
                args.id,
                target_id=getattr(args, "target_id", "") or "",
                name=getattr(args, "name", "") or "",
            )
        except Exception as exc:
            sys.exit(emit_error(said(exc), as_json=as_json))
        if as_json:
            emit_json(copy.to_dict())
            return
        print(tr(f"Duplicated agent {args.id!r} -> {copy.id!r}", f"已复制 Agent {args.id!r} -> {copy.id!r}"))
        return

    if verb == "rm":
        _A.delete(args.id)
        try:
            from openprogram.interfaces.channels import bindings as _b
            _b.remove_for_agent(args.id)
        except Exception:  # noqa: BLE001 - best-effort cleanup when deleting agent via CLI
            _log.warning("channel bindings not cleared for deleted agent %s", args.id, exc_info=True)
        if as_json:
            emit_json({"deleted": True, "id": args.id})
            return
        print(tr(f"Agent {args.id!r} removed", f"已移除 Agent {args.id!r}"))
        return

    if verb == "show":
        a = _A.get(args.id)
        if a is None:
            sys.exit(emit_error(tr(f"No agent {args.id!r}", f"没有 Agent {args.id!r}"), as_json=as_json))
        try:
            from openprogram.interfaces.channels import bindings as _b
            rows = _b.list_for_agent(a.id)
        except Exception:
            rows = []
        if as_json:
            emit_json({"agent": a.to_dict(), "bindings": rows})
            return
        emit_json(a.to_dict())
        print()
        print(tr("Channel bindings:", "渠道绑定："))
        if not rows:
            print(tr(
                "  (none — inbound messages fall back to the default "
                "agent if that's this one, otherwise ignored)",
                "  （无。只有当它是默认 Agent 时，才会处理入站消息）",
            ))
            return
        for r in rows:
            m = r["match"]
            peer = m.get("peer") or {}
            peer_str = (
                tr("  peer=", "  对端：") + f"{peer.get('kind', '?')}:{peer.get('id', '?')}"
                if peer else ""
            )
            print(tr(
                f"  · {r['id']}  channel={m.get('channel', '*')}  "
                f"account={m.get('account_id', '*')}{peer_str}",
                f"  · {r['id']}  渠道：{m.get('channel', '*')}  账号：{m.get('account_id', '*')}{peer_str}",
            ))
        return

    if verb == "set-default":
        try:
            _A.set_default(args.id)
        except Exception as exc:
            sys.exit(emit_error(said(exc), as_json=as_json))
        if as_json:
            emit_json({"default_agent": args.id})
            return
        print(tr(f"Default agent is now {args.id!r}", f"默认 Agent 现在是 {args.id!r}"))
        return

    # No subcommand — show the verb list + exit non-zero (uniform with
    # every other container verb; see cli._need_subcommand).
    parser.print_commands()
    sys.exit(2)
