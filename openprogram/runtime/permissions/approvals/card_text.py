"""What an approval card says, in English and Chinese.

The only place that words an approval. The wait keeps facts: the tool and its
arguments, the rules a longer yes keeps, the websites asked about, the words
of an outside agent. The sentences are made of them when the wait is read
(``execution.waits.shown_request``) and are not stored.
"""
from __future__ import annotations

import json
from typing import Any, Mapping

from openprogram.runtime.permissions import tool_profiles
from openprogram.runtime.permissions.identity import page_script
from openprogram.runtime.permissions.policy import keeps_screen_review, one_shot_approval
from openprogram.runtime.permissions.site_rules import PAYMENT, SIGN_IN

#: How the tool of a wait is named: a plan to approve, more access than the sandbox of an outside
#: agent gives, and a command that asks to leave the sandbox (``bash:sandbox-escalation``).
PLAN = "exit_plan_mode"
MORE_ACCESS = "permissions"
ESCALATION_SUFFIX = "sandbox-escalation"

_COMMAND_TOOLS = frozenset({"bash", "shell", "exec_command"})
_SITE_KINDS = {SIGN_IN: ("a sign-in page", "登录页面"), PAYMENT: ("a payment page", "付款页面")}


def _tool(request: Mapping[str, Any]) -> tuple[str, bool]:
    """The tool a wait is about, and whether its command asks to leave the sandbox."""
    name = str(request.get("tool") or "")
    plain = name.removesuffix(f":{ESCALATION_SUFFIX}")
    return plain, plain != name


def _effective(request: Mapping[str, Any]) -> tuple[str, dict[str, Any], bool]:
    """The effective target tool name, its arguments, and whether it asks to leave the sandbox."""
    tool, outside = _tool(request)
    raw_args = request.get("shown_args") or request.get("args") or {}
    args = dict(raw_args) if isinstance(raw_args, Mapping) else {}
    unwrapped = tool_profiles.unwrap_proxy(tool, args)
    if unwrapped is not None:
        return unwrapped[1], dict(unwrapped[2]), outside
    runs = str(request.get("runs") or "").strip()
    if runs and runs != tool:
        inner = args.get("arguments")
        if tool == "tool_search" and isinstance(inner, Mapping):
            return runs, dict(inner), outside
        return runs, args, outside
    return tool, args, outside


def heading(request: Mapping[str, Any]) -> tuple[str, str]:
    """What is asked."""
    tool, outside = _tool(request)
    name = str(request.get("runs") or tool)
    if outside:
        return "Run this command outside the sandbox?", "允许在沙箱外执行这条命令？"
    if name == PLAN:
        return "Approve this plan?", "批准这个计划？"
    if tool == MORE_ACCESS:
        return "Allow more access?", "允许额外权限？"
    if name in _COMMAND_TOOLS:
        return "Run this command?", "允许执行这条命令？"
    if name:
        return f"Run {name}?", f"允许执行 {name}？"
    prompt = str(request.get("prompt") or "")
    return prompt, prompt


def reasons(request: Mapping[str, Any]) -> tuple[str, str]:
    """Why it is asked, and what a yes covers; empty when the call says it all."""
    tool, outside = _tool(request)
    said: list[tuple[str, str]] = []
    if request.get("code_isolation") == "host":
        said.append(("This code runs without a sandbox. It has all the permissions of the account running OpenProgram.",
                     "这段代码没有沙箱隔离，拥有运行 OpenProgram 的账户的全部权限。"))
    if view := request.get("view_of"):
        said.append((f"The {view} view in this conversation asks to run it.", f"此对话中 {view} 的视图请求执行它。"))
    # The words of the agent are shown as it wrote them.
    own = str((request.get("args") or {}).get("justification") if outside else request.get("reason") or "").strip()
    said.append((own, own))
    if asked := request.get("asked_sites"):
        kinds = [(host, *_SITE_KINDS.get(why, ("set to ask", "设为询问"))) for host, why in asked]
        said.append((f"Your website rules ask first: {', '.join(f'{host} ({en})' for host, en, _ in kinds)}.",
                     f"网站规则要求先询问：{'、'.join(f'{host}（{zh}）' for host, _, zh in kinds)}。"))
    if root := request.get("write_root"):
        said.append((f"Allowing it for this conversation also lets it write to {root}",
                     f"允许此对话后，它还可以写入 {root}"))
    rules = request.get("kept_rules")
    eff_tool, _eff_args, _ = _effective(request)
    # The card of a screen names the application, the screen or the browser itself.
    if rules and not keeps_screen_review(eff_tool):
        shown = [raw.replace("\x1e", ", ") for raw in rules]
        listed = "\n".join(raw if len(raw) <= 300 else f"{raw[:300]}…" for raw in shown)
        said.append((f"Allowed for this conversation or always, this is what is no longer asked about:\n{listed}",
                     f"选择“允许此对话”或“始终允许”后，不再询问的是：\n{listed}"))
    return "\n\n".join(en for en, _ in said if en), "\n\n".join(zh for _, zh in said if zh)


def detail(request: Mapping[str, Any]) -> str:
    """What would run: the tool and its arguments, a long text with its middle left out, or the plan as written."""
    tool, outside = _tool(request)
    eff_tool, eff_args, _ = _effective(request)
    args = request.get("shown_args") or request.get("args") or {}
    if eff_tool == PLAN:
        plan_text = eff_args.get("plan") or (args.get("plan") if isinstance(args, Mapping) else None)
        return str(plan_text or request.get("detail") or "")
    if outside:
        args = {key: args[key] for key in ("command", "workdir") if args.get(key)}
    body = json.dumps(args, ensure_ascii=False, indent=2, default=str) if args else ""
    if (
        len(body) > 2000
        and eff_tool != "self_update"
        and not one_shot_approval(eff_tool, eff_args)
        and not page_script(eff_tool, eff_args)
    ):
        body = f"{body[:1200]}\n[…]\n{body[-600:]}"
    return f"{tool}\n{body}".rstrip()


def card_fields(request: Mapping[str, Any]) -> dict[str, Any]:
    """The words of the card of ``request``, as a frame carries them: English, and ``…_zh``."""
    prompt, reason = heading(request), reasons(request)
    return {
        "prompt": prompt[0], "prompt_zh": prompt[1], "reason": reason[0], "reason_zh": reason[1],
        "options": ["Allow", "Deny"], "options_zh": ["允许", "拒绝"], "detail": detail(request),
        # A plan is shown as written and not a second time as an argument.
        **({"shown_args": {}} if _effective(request)[0] == PLAN else {}),
    }


__all__ = ["ESCALATION_SUFFIX", "MORE_ACCESS", "PLAN", "card_fields", "heading"]
