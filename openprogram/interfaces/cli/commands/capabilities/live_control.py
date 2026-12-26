"""Look at or stop a Live Control session from the command line.

There is no ``start``: what a session does on the screen is shown by the
desktop App, which draws the border and the hints.
"""
from __future__ import annotations

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import worker_client
from openprogram.interfaces.cli.commands._output import emit_error, emit_json
from openprogram.interfaces.cli.commands.capabilities._words import labelled, word

_STATES = {
    "idle": ("waiting for an instruction", "等待指令"), "listening": ("listening", "正在听"),
    "thinking": ("looking at the screen", "正在查看屏幕"), "working": ("operating", "正在操作"),
    "confirming": ("waiting for your answer", "等待你回答"), "paused": ("paused", "已暂停"),
    "connecting": ("connecting", "正在连接"), "error": ("stopped at an error", "因错误停止"),
}
_JOBS = {
    "queued": ("starting", "正在启动"), "running": ("working", "正在执行"), "checking": ("checking the screen", "正在检查屏幕"),
    "done": ("done", "已完成"), "missing": ("not finished", "未完成"), "asking": ("waiting for your answer", "等待你回答"),
    "open": ("ended, not checked", "已结束，尚未检查"), "failed": ("failed", "失败"), "stopped": ("stopped", "已停止"),
}
_MODES = {
    "background": ("without your pointer", "不使用你的鼠标指针"), "dry-run": ("shows where, operates nothing", "只显示位置，不执行操作"),
    "drive": ("with the real pointer and keyboard", "使用真实的鼠标指针和键盘"),
}


def _request(method: str, path: str) -> tuple[int, dict]:
    status, payload = worker_client.request(
        worker_client.require_backend_endpoint(), method, path, direct=True, timeout=30)
    return status, payload if isinstance(payload, dict) else {}


def dispatch_live_control(args, parser) -> int:
    if not args.live_control_verb:
        parser.print_commands()
        return 2
    stopping = args.live_control_verb == "stop"
    status, payload = _request("POST", "/api/live-control/stop") if stopping else _request("GET", "/api/live-control/status")
    if status != 200:
        if payload.get("reason_code") == "live_control_not_enabled":
            return emit_error(tr("Live Control is turned off. Turn it on in the App, under Applications.",
                                 "实时控制未启用。请在 App 的“应用”中启用。"), as_json=args.json)
        return emit_error(tr(str(payload.get("error") or f"OpenProgram's Worker answered {status}."),
                             worker_client.problem(payload, f"OpenProgram 的 Worker 返回 {status}。")), as_json=args.json)
    if args.json:
        emit_json(payload)
        return 0
    if stopping:
        print(tr("Live Control stopped.", "实时控制已停止。") if payload.get("stopped")
              else tr("Live Control was not on.", "实时控制没有开启。"))
        return 0
    session = payload.get("active")
    if session:
        state = word(_STATES, session.get("state"))
        print(labelled("Live Control:", "实时控制：", tr(f"on, {state}", f"已开启，{state}"), 14))
        print(labelled("Mode:", "模式：", word(_MODES, session.get("mode")), 14))
        print(labelled("Model:", "模型：", session.get("planner_model") or "-", 14))
        if job := session.get("job"):
            detail = job.get("doing") or job.get("missing")
            status_text = word(_JOBS, job.get("status"))
            print(labelled("Work:", "任务：", status_text + (f" ({detail})" if detail else ""), 14))
        print(tr("Stop it with: openprogram live-control stop", "停止：openprogram live-control stop"))
    elif payload.get("available"):
        print(tr("Live Control: off. Start it in the App: the + menu of the message box, the tray icon, or its shortcut.",
                 "实时控制：未开启。请在 App 中启动：输入框的 + 菜单、托盘图标或快捷键。"))
    else:
        print(tr(f"Live Control: cannot start. {payload.get('reason') or ''}", f"实时控制：无法启动。{payload.get('reason') or ''}").rstrip())
    return 0
