"""``/permissions`` built-in slash command: interactive 12-layer permission decision inspector."""
from __future__ import annotations

import json
import re
from typing import Any

from openprogram.host._platform.language import tr

_USAGE = "Usage: /permissions explain <tool> [args_json] [--mode bypass|auto|ask|plan|acceptEdits] [--cwd PATH]"
_USAGE_ZH = "用法：/permissions explain <工具> [args_json] [--mode bypass|auto|ask|plan|acceptEdits] [--cwd 路径]"


def _parse_explain_args(rest: str) -> tuple[str, dict[str, Any], str | None, str | None, str | None]:
    text = (rest or "").strip()
    if not text:
        return "", {}, None, None, tr(_USAGE, _USAGE_ZH)

    args_dict: dict[str, Any] = {}
    brace = text.find("{")
    if brace >= 0:
        decoder = json.JSONDecoder()
        try:
            obj, end = decoder.raw_decode(text, brace)
        except ValueError as exc:
            return "", {}, None, None, tr(f"Invalid JSON arguments: {exc}", f"JSON 参数无效：{exc}")
        if not isinstance(obj, dict):
            return "", {}, None, None, tr("Arguments JSON must be an object.", "JSON 参数必须是对象。")
        args_dict = obj
        left, right = brace, end
        if left > 0 and right < len(text) and text[left - 1] in ("'", '"') and text[right] == text[left - 1]:
            left -= 1
            right += 1
        text = (text[:left] + " " + text[right:]).strip()

    tokens = text.split()
    positional: list[str] = []
    mode_override: str | None = None
    cwd_override: str | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--mode" and i + 1 < len(tokens):
            mode_override = tokens[i + 1]
            i += 2
        elif tok.startswith("--mode="):
            mode_override = tok.split("=", 1)[1]
            i += 1
        elif tok == "--cwd" and i + 1 < len(tokens):
            cwd_override = tokens[i + 1]
            i += 2
        elif tok.startswith("--cwd="):
            cwd_override = tok.split("=", 1)[1]
            i += 1
        elif tok.startswith("--"):
            return "", {}, None, None, tr(f"Unknown option: {tok}", f"未知选项：{tok}")
        else:
            positional.append(tok)
            i += 1

    if not positional:
        return "", {}, None, None, tr(_USAGE, _USAGE_ZH)
    if len(positional) > 1:
        return "", {}, None, None, tr(
            "Too many positional arguments. Pass tool arguments as a JSON object, e.g. /permissions explain bash {\"command\":\"ls\"}.",
            "位置参数过多。请以 JSON 对象传入工具参数，例如 /permissions explain bash {\"command\":\"ls\"}。",
        )
    return positional[0], args_dict, mode_override, cwd_override, None


def permissions_builtin_handler(session_ctx: dict[str, Any], raw_args: str) -> dict[str, str]:
    from openprogram.host import runtime_facts
    from openprogram.runtime.permissions.inspector import explain_permission_decision
    from openprogram.runtime.permissions.modes import global_default_permission

    if (session_ctx or {}).get("scoped"):
        return {"text": tr(
            "Only the owner of this computer can inspect its permission decisions.",
            "只有这台电脑的所有者可以查看权限判定详情。",
        )}

    stripped = (raw_args or "").strip()
    if not stripped or stripped.lower() in {"help", "-h", "--help"}:
        default_mode = global_default_permission()
        return {"text": "\n".join([
            tr(f"Default permission mode: `{default_mode}`", f"默认权限模式：`{default_mode}`"),
            tr(_USAGE, _USAGE_ZH),
        ])}

    head_match = re.match(r"(\S+)(?:\s+(.*))?\Z", stripped, re.DOTALL)
    head = head_match[1].lower() if head_match else ""
    tail = (head_match[2] or "") if head_match else ""
    if head != "explain":
        return {"text": tr(_USAGE, _USAGE_ZH)}

    tool_name, args_dict, mode_override, cwd_override, err = _parse_explain_args(tail)
    if err:
        return {"text": err}

    session_id = str((session_ctx or {}).get("session_id") or "") or None
    cwd = cwd_override or (session_ctx or {}).get("cwd")
    if not cwd and session_id:
        try:
            cwd = runtime_facts.session_workdir(session_id)
        except Exception:
            cwd = None
    try:
        report = explain_permission_decision(
            tool_name,
            args_dict,
            session_id=session_id,
            permission_mode=mode_override,
            cwd=cwd,
        )
    except ValueError as exc:
        return {"text": tr(f"/permissions explain error: {exc}", f"/permissions explain 出错：{exc}")}
    return {"text": str(report.get("markdown") or "")}


__all__ = ["permissions_builtin_handler"]
