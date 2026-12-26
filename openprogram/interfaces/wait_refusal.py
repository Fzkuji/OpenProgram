"""Why an answer to a wait (an approval, a question, a protected form) was not taken, in English and Chinese.

:data:`WAIT_REFUSALS` is the one table of these sentences. The command line and the
channels read it here; ``scripts/generators/wire_types.py`` writes it for the web page,
the terminal interface and the phone App. A code that is not in it is shown as the code.
"""
from __future__ import annotations

from typing import TypedDict


class WaitRefusal(TypedDict):
    message: str
    message_zh: str
    #: Whether the wait is over. Otherwise it can be answered again.
    over: bool


_CLOSED: WaitRefusal = {"message": "This request is already closed.", "message_zh": "这个请求已经关闭。", "over": True}
_NOT_ALLOWED: WaitRefusal = {
    "message": "You are not allowed to answer this request.", "message_zh": "你没有权限回答这个请求。", "over": False}

WAIT_REFUSALS: dict[str, WaitRefusal] = {
    "wait_not_open": _CLOSED,
    "wait_generation": _CLOSED,
    "wait_expired": _CLOSED,
    "wait_not_found": _CLOSED,
    "stale_live_owner": _CLOSED,
    "terminal": _CLOSED,
    "not_found": {
        "message": "This computer does not have the task, or you may not access it.",
        "message_zh": "这台电脑上没有该任务，或你无权访问。",
        "over": True,
    },
    "stale_version": {
        "message": "The task has changed since. Try again.",
        "message_zh": "任务状态已经变化，请重试。",
        "over": False,
    },
    "invalid_wait_answer": {
        "message": "The request does not take this answer.",
        "message_zh": "这个请求不接受此答案。",
        "over": False,
    },
    "unauthorized": _NOT_ALLOWED,
    "forbidden": _NOT_ALLOWED,
    "request_too_large": {
        "message": "The entries are too long.",
        "message_zh": "输入的内容太长。",
        "over": False,
    },
    "secure_input_incomplete": {
        "message": "Fill in every field.",
        "message_zh": "请填写每一项。",
        "over": False,
    },
    "secure_input_too_long": {
        "message": "One of the entries is longer than its field takes.",
        "message_zh": "有一项超过了对应输入框允许的长度。",
        "over": False,
    },
    "secure_input_not_text": {
        "message": "An entry is one line of text.",
        "message_zh": "每一项只能是一行文字。",
        "over": False,
    },
    "secure_input_busy": {
        "message": "The agent is using this page right now. Try again in a moment.",
        "message_zh": "Agent 正在使用这个页面，请稍后重试。",
        "over": False,
    },
    "secure_input_moved_on": {
        "message": "The page or the command has changed since the question, so nothing was filled in. The agent can ask again.",
        "message_zh": "提问之后页面或命令已经变化，因此没有填入任何内容。Agent 可以重新请求。",
        "over": True,
    },
    "secure_input_failed": {
        "message": "The page or the command did not take it. The agent can ask again.",
        "message_zh": "页面或命令没有接受输入。Agent 可以重新请求。",
        "over": True,
    },
    "secure_input_unavailable": {
        "message": "The run that asked has ended. Nothing was filled in.",
        "message_zh": "发出请求的运行已经结束，没有填入任何内容。",
        "over": True,
    },
}


__all__ = ["WAIT_REFUSALS", "WaitRefusal"]
