"""``openprogram execution wait-fill``: a protected form, filled in on the terminal."""
from __future__ import annotations

import sys
import urllib.parse
import uuid
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import terminal, worker_client

_REFUSED = {
    "secure_input_incomplete": ("Every field needs a value.", "请填写所有项目。"),
    "secure_input_too_long": ("One of the entries is longer than its field takes.", "有一项超出了该输入框的长度。"),
    "secure_input_not_text": ("An entry is one line of text.", "每一项只能是一行文字。"),
    "secure_input_busy": ("The agent is using this page right now. Try again in a moment.", "Agent 正在使用此页面，请稍后重试。"),
    "secure_input_moved_on": ("The page or the command has changed since the question, so nothing was filled in.",
                              "提问之后页面或命令已发生变化，因此没有填入任何内容。"),
    "secure_input_failed": ("The page or the command did not take it.", "页面或命令没有接受输入。"),
    "secure_input_unavailable": ("The run that asked has ended. Nothing was filled in.", "发起询问的运行已结束，没有填入任何内容。"),
}
_KINDS = {"password": ("Password", "密码"), "pin": ("PIN", "PIN 码"), "code": ("One-time code", "一次性验证码")}


def _line(value: Any) -> str:
    """One line of what a page or a command says, without what a terminal would act on."""
    return terminal.clip(" ".join(str(value or "").split()), 600)


def _open_form(answer: Any, wait_id: str | None) -> dict[str, Any] | None:
    asked = answer.get("questions") if isinstance(answer, dict) else None
    forms = [one for one in asked or [] if isinstance(one, dict) and one.get("kind") == "secure_input"]
    return next((one for one in forms if wait_id in (None, one.get("id"))), None)


def fill(session_id: str, *, wait_id: str | None = None) -> int:
    endpoint = worker_client.require_backend_endpoint()
    _, answer = worker_client.request(
        endpoint, "GET", f"/api/questions?session_id={urllib.parse.quote(session_id, safe='')}")
    wait = _open_form(answer, wait_id)
    form = (wait or {}).get("secure_form")
    if wait is None or not isinstance(form, dict):
        print(tr("No protected form is open in this conversation.", "这个对话中没有打开的受保护表单。"), file=sys.stderr)
        return 1

    if form.get("target") == "command":
        print(tr("Protected form for a command: ", "命令的受保护表单：") + _line(form.get("command")))
        if form.get("asks"):
            print(_line(form["asks"]))
        print(tr("Goes only into this command, followed by Enter. The agent does not get it, and it is not saved.",
                 "只会输入到此命令并按下 Enter。Agent 不会得到它，也不会保存。"))
    else:
        site, address = _line(form.get("site")), _line(form.get("address"))
        print(tr(f"Protected form for {site}: {address}", f"{site} 的受保护表单：{address}"))
        if form.get("embedded_in"):
            print(tr("In a frame of: ", "位于以下页面的框架中：") + _line(form["embedded_in"]))
        if form.get("local"):
            print(tr("A program on this computer serves this page, not a website. "
                     "It gets what you enter, also if the agent started it.",
                     "此页面由这台电脑上的程序提供，不是网站。你输入的内容会交给该程序，即使它是 Agent 启动的。"))
        if form.get("insecure"):
            print(tr("This page is not encrypted (http). Others on the network can read what you enter.",
                     "此页面未加密（http），网络中的其他人可以读取你输入的内容。"))
        print(tr("Goes only into this page's fields. The agent does not get it, and it is not saved.",
                 "只会填入此页面的输入框。Agent 不会得到它，也不会保存。"))
    if form.get("reason"):
        print(tr("The agent's reason: ", "Agent 说明的原因：") + _line(form["reason"]))

    values = {}
    try:
        for field in form.get("fields") or []:
            label = _line(field.get("label")) or tr(*_KINDS.get(field.get("kind"), ("Value", "值")))
            values[field["name"]] = terminal.read_secret(tr(f"{label} (not shown): ", f"{label}（不显示）："))
    except (EOFError, KeyboardInterrupt):
        print(tr("\nNothing was filled in. The form is still open.", "\n没有填入任何内容。表单仍然打开。"), file=sys.stderr)
        return 130
    status, answer = worker_client.request(endpoint, "POST", "/api/execution/wait/secure-input", {
        "type": "execution.command", "action": "execution.wait.answer",
        "command_id": f"cli-form-{uuid.uuid4().hex}",
        "execution_id": wait["execution_id"], "expected_version": wait["expected_version"],
        "payload": {"wait_id": wait["id"], "generation": wait["wait_generation"]}, "values": values,
    })
    command = answer.get("command") if isinstance(answer, dict) else None
    if isinstance(command, dict) and command.get("status") == "applied":
        print(tr("Filled in.", "已填入。"))
        return 0
    code = (command or {}).get("rejection_code") or (answer.get("error") if isinstance(answer, dict) else None)
    print(tr(*_REFUSED.get(str(code), (f"Not accepted ({code or f'worker returned {status}'}).",
                                       f"未被接受（{code or f'Worker 返回了 {status}'}）。"))), file=sys.stderr)
    return 1
