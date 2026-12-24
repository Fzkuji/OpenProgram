"""用量限制之后的自动继续, 在聊天软件里怎么说、怎么改.

限制结束一轮时, 会话会在重置后自己接着跑 (``runtime.conversation.limit_continuation``),
回复照常发回这个聊天. 这里把那条记录写成一句话附在出错消息后面, 并实现
``/continue`` (要它继续) 和 ``/continue cancel`` (取消).
"""
from __future__ import annotations

import time
from typing import Any, Mapping, Optional

NOTHING_TO_CONTINUE = "这个对话没有被用量限制打断，不需要继续。"
USAGE = "用法：/continue 或 /continue cancel"


def _clock(seconds: float, now: float) -> str:
    at, today = time.localtime(seconds), time.localtime(now)
    said = time.strftime("%H:%M", at)
    return said if at[:3] == today[:3] else f"{at.tm_mon}月{at.tm_mday}日 {said}"


def limit_line(view: Optional[Mapping[str, Any]], *, now: Optional[float] = None) -> str:
    """One line on whether and when the conversation goes on, or "" when nothing is kept for it."""
    if not view:
        return ""
    now = time.time() if now is None else now
    state = view.get("state")
    if state == "ended":
        return "自动继续后又出错了，没有做完。发送消息可以接着进行。"
    if state == "waiting":
        at = float(view.get("continues_at") or 0)
        if at <= now:
            return "正在自动继续。"
        return f"用量限制重置后会在 {_clock(at, now)} 自动继续，回复发到这里。发送 /continue cancel 可以取消。"
    why = {
        "cancelled": "已取消自动继续。",
        "off": "设置里关闭了自动继续。",
        "stopped": f"已连续自动继续 {view.get('max_in_a_row')} 次，不再自动继续。",
        "expired": "限制重置时 OpenProgram 没有运行。",
        "failed": "没能自动继续这个对话。",
    }.get(str(state))
    if why is None:
        return ""
    reset = float(view.get("resets_at") or 0)
    if reset > now:
        return f"{why}限制在 {_clock(reset, now)} 重置，发送 /continue 可以让它到时继续。"
    return f"{why}发送 /continue 可以现在继续。"


def after_failure(session_id: str, execution_id: Optional[str]) -> str:
    """What to add to the error of a turn that a limit ended."""
    if not execution_id:
        return ""
    from openprogram.runtime.conversation import limit_continuation
    return limit_line(limit_continuation.of_conversation(session_id).get(execution_id))


def continue_command(session_id: str, arg: str) -> str:
    """``/continue [cancel]``."""
    from openprogram.runtime.conversation import limit_continuation
    if arg not in ("", "cancel"):
        return USAGE
    view = limit_continuation.latest(session_id)
    if view is None or view["state"] == limit_continuation.NOT_CONTINUED:
        return NOTHING_TO_CONTINUE
    change = limit_continuation.cancel if arg else limit_continuation.ask
    return limit_line(change(session_id, view["reply_id"])) or NOTHING_TO_CONTINUE
