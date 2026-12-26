"""Why an outside agent could not run a turn, in both languages.

The sentences are ``message`` and ``zh``, what an exception for a person is
made with (``host/_platform/language.py``, :func:`said`). :func:`agent_failed` makes the
error of a turn from what the agent said.
"""
from __future__ import annotations

import time
from typing import TYPE_CHECKING, Optional

from openprogram.host._platform.language import chinese_of

if TYPE_CHECKING:
    from openprogram.host.machines import Machine
    from openprogram.models.providers.failures.errors import ErrorReason, LLMError

#: The key of Model Services an agent is given where it has no sign-in of its own.
_KEYS = {"claude-code": "Anthropic", "gemini-cli": "Google"}

REMOVED = {
    "message": "This conversation's agent was removed from OpenProgram. Choose another one in the Harness menu.",
    "zh": "这个对话的 Agent 已从 OpenProgram 移除。请在 Harness 菜单里选择其他 Agent。",
}


def _setup(harness_id: str, machine: Optional["Machine"]) -> dict[str, str]:
    from openprogram.runtime.harnesses.machine import setup, setup_here
    return setup(machine, harness_id) if machine is not None else setup_here(harness_id) or {}


def not_installed(label: str, harness_id: str, machine: Optional["Machine"] = None) -> dict[str, str]:
    install = _setup(harness_id, machine).get("install")
    where, where_zh = ("this computer", "这台电脑") if machine is None else (machine.name, f"{machine.name} ")
    there, there_zh = (" there", "在那里") if machine is not None else (" in a terminal", "在终端") if install else ("", "")
    en, zh = (f"Run `{install}`", f"运行 `{install}`") if install else ("Install it", "安装它")
    return {
        "message": f"{label} is not installed on {where}. {en}{there}, or choose another agent in the Harness menu.",
        "zh": f"{where_zh}上没有安装 {label}。请{there_zh}{zh}，或在 Harness 菜单里选择其他 Agent。",
    }


def runs_here_only(label: str, machine: "Machine") -> dict[str, str]:
    return {
        "message": f"{label} runs on this computer only, and this conversation's folder is on {machine.name}. "
                   "Choose another agent in the Harness menu.",
        "zh": f"{label} 只能在这台电脑上运行，而这个对话的文件夹在 {machine.name} 上。请在 Harness 菜单里选择其他 Agent。",
    }


def not_started(label: str, why: object = "") -> dict[str, str]:
    """``why`` is what the agent said last, or the error that kept it from starting."""
    zh = chinese_of(why) or str(why)
    return {"message": f"{label} did not start" + (f": {why}" if str(why) else ""),
            "zh": f"{label} 没有启动" + (f"：{zh}" if zh else "")}


def stopped(label: str, why: str = "") -> dict[str, str]:
    return {"message": f"{label} stopped unexpectedly" + (f": {why}" if why else ""),
            "zh": f"{label} 意外退出" + (f"：{why}" if why else "")}


def signed_out(label: str, harness_id: str, machine: Optional["Machine"] = None, *, command: str = "") -> dict[str, str]:
    """The agent has no sign-in, or it was refused. ``command`` signs in to an agent :func:`machine.setup` knows none of."""
    known = _setup(harness_id, machine)
    command, then = known.get("signIn") or command, known.get("then")
    where, where_zh = ("in a terminal", "终端") if machine is None else (f"on {machine.name}", f" {machine.name} 上")
    en = f"Run `{command}` {where}" + (f" and enter `{then}`" if then else "") if command else "Sign in with its own program"
    zh = f"请在{where_zh}运行 `{command}`" + (f"，然后输入 `{then}`" if then else "") if command else "请用它自己的程序登录"
    # An SSH host gets no key of this computer.
    if (key := _KEYS.get(harness_id)) and (machine is None or machine.method == "wsl"):
        en += f", or check the {key} API key in Settings → Model Services"
        zh += f"，或在“设置 → 模型服务”中检查 {key} API 密钥"
    return {"message": f"{label} is not signed in, or its sign-in was refused. {en}, then send the message again.",
            "zh": f"{label} 没有登录，或登录被拒绝。{zh}，再重新发送消息。"}


def agent_failed(label: str, harness_id: str, provider: str, said: object = "", *, model: Optional[str] = None,
                 machine: Optional["Machine"] = None, reason: Optional["ErrorReason"] = None,
                 spent: Optional[dict] = None) -> "LLMError":
    """The error of a turn that ended with ``said``: the agent's words, or an error that is worded already (``zh``).

    ``reason`` is what a value of the agent, or this program, says it was. Without one the agent's words are read
    as a provider's are (:func:`read_failure`). A spent plan is a ``rate_limit`` here: the turn goes on once it
    resets. ``spent`` is the cause record of the plan the agent reports: a value too, and more exact than its sentence.
    """
    from openprogram.models.providers.failures.errors import (
        Entry, ErrorReason, LLMError, failure_cause, read_failure,
    )
    from openprogram.models.providers.failures.limit_reset import reset_from_text
    text, zh = str(said), chinese_of(said)
    reason = ErrorReason.RATE_LIMIT if spent else reason
    entry = Entry("", reason or ErrorReason.UNKNOWN) if reason or zh else read_failure(RuntimeError(text))
    reason = ErrorReason.RATE_LIMIT if entry.name == "quota" else entry.reason
    failure = spent
    now = time.time()
    resets_at = reset_from_text(text, now) if entry.name == "rate" and failure is None else None
    if zh:
        failure = {"message": text, "message_zh": zh}
    elif reason is ErrorReason.AUTHENTICATION:
        told = signed_out(label, harness_id, machine)
        failure = {"message": told["message"], "message_zh": told["zh"]}
        text = f"{text} {told['message']}" if text else told["message"]
    error = LLMError(message=text if text.startswith(label) else f"{label}: {text}", reason=reason, provider=provider,
                     model=model, failure=failure, retry_after_s=resets_at - now if resets_at else None)
    error.read_entry = entry  # type: ignore[attr-defined]
    error.failure = failure_cause(error)
    return error


__all__ = ["REMOVED", "agent_failed", "not_installed", "not_started", "runs_here_only", "signed_out", "stopped"]
