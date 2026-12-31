"""/goal command — shared by the Rich REPL, the web chat handler and
the commands registry: set / status / clear against a session."""
from __future__ import annotations

import math
import shlex
from typing import Optional

# Cross-function calls go through the package object so monkeypatches on
# ``openprogram.programs.tools.planning.goal`` (the tests' seam) hit every internal call
# site — ``from .state import save_goal`` would freeze the original
# binding and bypass patches.
import openprogram.programs.tools.planning.goal as _goal
from openprogram.host._platform.language import current, tr


BUDGET_KEYS = ("max_tokens", "max_elapsed_s", "max_cost_usd")
#: How long a persistent Goal runs when no time is given, and the longest it may be given.
PERSISTENT_DEFAULT_S = 24 * 3600.0
PERSISTENT_MAX_S = 30 * 24 * 3600.0
_DURATION_UNITS = {"s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def duration_seconds(text: str) -> float | None:
    """``24h``, ``90m``, ``2d``, ``3600s`` or a bare number of hours, in seconds; None
    when ``text`` is not a duration."""
    text = (text or "").strip().lower()
    unit = _DURATION_UNITS.get(text[-1:]) if text else None
    number = text[:-1] if unit else text
    try:
        value = float(number)
    except ValueError:
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return value * (unit or 3600.0)


def _cancel_execution(session_id: str, goal: dict) -> None:
    _goal.request_goal_stop(goal, session_id)


def apply_goal_action(session_id: str, action: str, /, **values) -> dict:
    from . import chat
    with chat.locked(session_id):
        return _apply_goal_action(session_id, action, **values)


def _apply_goal_action(session_id: str, action: str, /, **values) -> dict:
    """Apply one UI/TUI Goal action and return the committed projection."""
    goal = _goal.load_goal(session_id)
    if not goal:
        raise ValueError(tr("No Goal exists for this session", "这个对话没有 Goal"))
    _goal.check_goal_preconditions(goal, values.get("expected"))
    action = action.strip().lower()
    if action == "verify":
        from .chat import verify_from_controls
        return verify_from_controls(session_id, values.get("expected"))
    goal["control_version"] = int(goal.get("control_version") or 0) + 1
    if action == "pause":
        if goal.get("status") not in _goal.RUNNING_STATUSES:
            raise ValueError(tr("Only a running Goal can be paused", "只有运行中的 Goal 可以暂停"))
        goal.update({
            "status": "paused",
            "phase": "paused",
            "recoverable": True,
            "pause_reason": "user",
            "stop_requested": True,
            "last_reason": "Goal paused by the user.",
        })
        _goal.checkpoint_active_elapsed(goal, stop=True)
        _goal.save_goal(session_id, goal)
    elif action == "edit":
        prompt = str(values.get("prompt") or "").strip()
        if not prompt:
            raise ValueError(tr("Goal prompt cannot be empty", "Goal 的目标不能为空"))
        goal.update({
            "text": prompt,
            "revision": int(goal.get("revision") or 1) + 1,
            "status": "paused",
            "phase": "paused",
            "recoverable": True,
            "pause_reason": "edited",
            "stop_requested": True,
            "last_reason": "Goal was edited; resume to work on the new revision.",
        })
        _goal.checkpoint_active_elapsed(goal, stop=True)
        _goal.save_goal(session_id, goal)
    elif action == "budget":
        budget = dict(goal.get("budget") or {})
        for key in BUDGET_KEYS:
            if key in values:
                parse = _goal.positive_int if key == "max_tokens" else _goal.positive_float
                budget[key] = parse(values[key], name=key)
        goal["budget"] = budget
        _goal.save_goal(session_id, goal)
    elif action == "deadline":
        # A wall-clock end for the Goal; None removes it. Rests count toward it.
        seconds = values.get("seconds")
        if seconds is None:
            goal.pop("deadline_at", None)
            goal.pop("persistent", None)
        else:
            seconds = float(seconds)
            if not 0 < seconds <= PERSISTENT_MAX_S:
                raise ValueError(tr("A Goal deadline is between a moment and 30 days from now", "Goal 的截止时间必须在今后 30 天以内"))
            import time
            goal["deadline_at"] = time.time() + seconds
            goal["persistent"] = True
        _goal.save_goal(session_id, goal)
    elif action == "wake":
        # End a rest now: its wake looks at the time again within a few seconds.
        if goal.get("status") != "active" or goal.get("phase") != "resting" or not isinstance(goal.get("rest"), dict):
            raise ValueError(tr("The Goal is not resting", "Goal 当前没有在休息"))
        import time
        goal["rest"] = {**goal["rest"], "until": time.time()}
        _goal.save_goal(session_id, goal)
        from . import chat
        chat.wake_after_rest(session_id, str(goal.get("execution_id") or ""))
    elif action in {"clear", "cancel"}:
        goal.update({
            "status": "cancelled",
            "phase": "terminal",
            "recoverable": False,
            "stop_requested": True,
            "last_reason": "Goal cancelled by the user.",
        })
        _goal.checkpoint_active_elapsed(goal, stop=True)
        _goal.save_goal(session_id, goal)
    elif action == "stop":
        if not goal.get("stop_requested"):
            raise ValueError(tr("No saved Goal stop request to retry", "没有可以重试的 Goal 停止请求"))
    else:
        raise ValueError(tr(f"Unknown Goal action: {action}", f"未知的 Goal 操作：{action}"))
    _goal._emit_goal_update(None, session_id, goal)
    if action in {"pause", "edit", "cancel", "clear", "stop"}:
        _cancel_execution(session_id, goal)
    return goal


def handle_goal_command(session_id: str, raw_args: str) -> dict:
    """Report unavailable storage without interpreting it as an absent Goal."""
    try:
        return _handle_goal_command(session_id, raw_args)
    except (_goal.GoalStateUnavailable, ValueError, _goal.GoalStopUnconfirmed) as exc:
        return {"text": str(exc), "send_text": None}


def _handle_goal_command(session_id: str, raw_args: str) -> dict:
    """Execute ``/goal <args>`` against a session; any other text sets a new Goal."""
    if not session_id:
        return {"text": tr("No active session.", "没有打开的对话。"), "send_text": None}
    args = (raw_args or "").strip()

    if not args or args.lower() == "status":
        return {"text": _goal._status_text(_goal.load_goal(session_id), session_id),
                "send_text": None}

    head = args.split()[0].lower()
    if args.lower() == "help":
        return {"text": tr(
            "/goal | /goal status — show objective, usage, limits and steps\n"
            "/goal --set <objective> — start a Goal, even if its first word names a control\n"
            "/goal pause | resume | wake (end a rest) | verify | cancel | clear | stop (retry saved stop)\n/goal edit <objective>\n"
            "/goal budget max_tokens=10000 max_elapsed_s=3600 max_cost_usd=5\n"
            "You can also use tokens, elapsed and cost. Zero removes a limit.\n"
            "/goal persistent [24h] <objective> — keep working, resting and waking by itself until the time is up\n"
            "/goal deadline 24h | off — give the current Goal a deadline, or remove it",
            "/goal | /goal status — 显示目标、用量、上限和步骤\n"
            "/goal --set <目标> — 开始一个 Goal，即使目标的第一个词与控制命令同名\n"
            "/goal pause | resume | wake（结束休息）| verify | cancel | clear | stop（重试已保存的停止请求）\n/goal edit <目标>\n"
            "/goal budget max_tokens=10000 max_elapsed_s=3600 max_cost_usd=5\n"
            "也可以写 tokens、elapsed 和 cost。0 表示取消上限。\n"
            "/goal persistent [24h] <目标> — 持续工作，自动休息和继续，直到时间结束\n"
            "/goal deadline 24h | off — 给当前 Goal 设置截止时间，或取消"
        ), "send_text": None}
    if head == "budget":
        try:
            options = _budget_options(shlex.split(args)[1:])
            if not options:
                raise ValueError(tr("Usage: /goal budget max_tokens=10000 max_cost_usd=5 (zero removes a limit)",
                                    "用法：/goal budget max_tokens=10000 max_cost_usd=5（0 表示取消上限）"))
            apply_goal_action(session_id, "budget", **options)
            return {"text": tr("Goal limits saved.", "已保存 Goal 的上限。"), "send_text": None}
        except ValueError as exc:
            return {"text": str(exc), "send_text": None}
    if head == "deadline":
        rest = args[len(args.split()[0]):].strip().lower()
        seconds = None if rest in {"off", "none", "0", "clear"} else duration_seconds(rest)
        if seconds is None and rest not in {"off", "none", "0", "clear"}:
            return {"text": tr("Usage: /goal deadline 24h (or 90m, 2d), /goal deadline off",
                               "用法：/goal deadline 24h（或 90m、2d），/goal deadline off"), "send_text": None}
        try:
            apply_goal_action(session_id, "deadline", seconds=seconds)
        except ValueError as exc:
            return {"text": str(exc), "send_text": None}
        return {"text": tr("Goal deadline removed.", "已取消 Goal 的截止时间。") if seconds is None
                else tr("Goal deadline saved. ", "已保存 Goal 的截止时间。")
                + _goal._status_text(_goal.load_goal(session_id), session_id), "send_text": None}
    if head == "persistent":
        words = args.split()[1:]
        seconds = duration_seconds(words[0]) if words else None
        objective = " ".join(words[1:] if seconds is not None else words).strip()
        seconds = seconds if seconds is not None else PERSISTENT_DEFAULT_S
        if not objective:
            return {"text": tr("Usage: /goal persistent [24h] <objective>", "用法：/goal persistent [24h] <目标>"), "send_text": None}
        if seconds > PERSISTENT_MAX_S:
            return {"text": tr("A persistent Goal runs for 30 days at most.", "持续运行的 Goal 最长 30 天。"), "send_text": None}
        from . import chat
        chat.create(session_id, objective, deadline_s=seconds)
        return {"text": tr("Persistent Goal saved; working in this conversation until its deadline.",
                           "已保存持续运行的 Goal，会在这个对话中工作到截止时间。"),
                "send_text": objective, "starts_goal": True}
    if head in _goal._CLEAR_VERBS:
        try:
            apply_goal_action(session_id, "cancel")
        except ValueError:
            return {"text": tr("No Goal to cancel.", "没有可以取消的 Goal。"), "send_text": None}
        return {"text": tr("Goal cancellation saved. ", "已取消 Goal。") + _goal._status_text(_goal.load_goal(session_id), session_id), "send_text": None}
    if head == "stop":
        try:
            stopped = apply_goal_action(session_id, "stop")
        except ValueError as exc:
            return {"text": str(exc), "send_text": None}
        return {"text": _goal._status_text(stopped, session_id), "send_text": None}
    if head == "wake":
        try:
            apply_goal_action(session_id, "wake")
        except ValueError as exc:
            return {"text": str(exc), "send_text": None}
        return {"text": tr("Goal rest ended; it continues in a moment.", "已结束休息，Goal 稍后继续。"), "send_text": None}
    if head == "pause":
        try:
            apply_goal_action(session_id, "pause")
        except ValueError as exc:
            return {"text": str(exc), "send_text": None}
        return {"text": tr("Goal pause saved. ", "已暂停 Goal。") + _goal._status_text(_goal.load_goal(session_id), session_id), "send_text": None}
    if head == "verify":
        apply_goal_action(session_id, "verify")
        return {"text": tr("Verifying Goal evidence in an independent conversation turn.", "正在用独立的一轮验收 Goal。"), "send_text": None}
    if head == "resume":
        goal = _goal.load_goal(session_id)
        if not goal or goal.get("status") not in _goal.RESUMABLE_STATUSES:
            return {"text": tr("No resumable Goal.", "没有可以继续的 Goal。"), "send_text": None}
        from . import chat
        chat.resume(session_id)
        return {"text": tr("Resuming Goal in this conversation.", "正在这个对话中继续 Goal。"),
                "send_text": "Continue the active Goal and its open task."}
    if head == "edit":
        prompt = args[len(args.split()[0]):].strip()
        try:
            edited = apply_goal_action(session_id, "edit", prompt=prompt)
        except ValueError as exc:
            return {"text": str(exc), "send_text": None}
        return {"text": tr(f"Goal revision {edited.get('revision')} saved. Use /goal resume to continue.",
                           f"已保存 Goal 的第 {edited.get('revision')} 版。用 /goal resume 继续。"), "send_text": None}

    # Explicit objectives can begin with a control verb. Preserve ordinary
    # prompts such as "set up a workspace" on free-text surfaces.
    if head == "--set":
        args = args[len(head):].strip()
        if not args:
            return {"text": tr("Usage: /goal --set <objective>", "用法：/goal --set <目标>"), "send_text": None}
    from . import chat
    chat.create(session_id, args)
    # ``starts_goal`` marks the message that carries the objective; a surface
    # that draws that message labels it Goal and shows no ``text`` line.
    return {"text": tr("Goal saved; working in this conversation.", "已保存 Goal，开始在这个对话中工作。"), "send_text": args,
            "starts_goal": True}


_ACTS_AT_ONCE = frozenset({"status", "budget", "deadline", "stop", "wake", "pause", "verify", "edit"})


def starts_turn(raw_args: str) -> bool:
    """Whether ``/goal <args>`` begins a turn: an objective or ``resume`` does, a control of the Goal does not."""
    args = (raw_args or "").strip()
    head = args.split()[0].lower() if args else ""
    return bool(head) and args.lower() != "help" and head not in _ACTS_AT_ONCE and head not in _goal._CLEAR_VERBS


def _budget_options(parts):
    aliases = {"tokens": "max_tokens", "elapsed": "max_elapsed_s", "cost": "max_cost_usd"}
    options = {}
    for part in parts:
        key, separator, value = part.partition("=")
        key = aliases.get(key.lower(), key.lower())
        if not separator or not value.strip() or key not in BUDGET_KEYS or key in options:
            raise ValueError(tr("Invalid or duplicate Goal setting: ", "无效或重复的 Goal 设置：") + part)
        options[key] = value
    return options


def _status_text(goal: Optional[dict], session_id: str = "") -> str:
    if not goal:
        return tr("No goal set. /goal --set <objective> to set one.", "没有设置 Goal。用 /goal --set <目标> 设置。")
    revision, version = int(goal.get('revision') or 1), int(goal.get('version') or 0)
    lines = [
        f"Goal [{_status_word(goal.get('status'))}]: {goal.get('text') or ''}",
        f"  id: {goal.get('goal_id') or 'legacy'} · " + tr(f"revision {revision} · version {version}", f"修订 {revision} · 版本 {version}"),
    ]
    usage = goal.get("usage") or {}
    observed = _goal.goal_execution_state(goal, session_id)
    lines.append(
        tr("  execution: untracked", "  执行：未跟踪")
        if observed["status"] == "untracked" else
        tr(f"  execution: {observed['status']} · stop confirmed: {observed['finished'] is True}",
           f"  执行：{observed['status']} · {'已确认停止' if observed['finished'] is True else '尚未确认停止'}")
    )
    budget = goal.get("budget") or {}
    lines.append(tr("  limits: ", "  上限：") + ", ".join(
        f"{key}={budget.get(key) if budget.get(key) is not None else tr('unlimited', '不限')}"
        for key in BUDGET_KEYS
    ))
    if usage:
        lines.append(
            tr(f"  usage: {int(usage.get('total_tokens') or 0)} tokens · ", f"  用量：{int(usage.get('total_tokens') or 0)} token · ")
            + (f"${float(usage['cost_usd']):.4f}" if usage.get("cost_known") is True
               and isinstance(usage.get("cost_usd"), (int, float)) and math.isfinite(usage["cost_usd"])
               else tr("cost unknown", "费用未知"))
        )
        qualifier = tr("at least ", "至少 ") if usage.get("active_time_known") is False else ""
        suffix = tr("; interrupted interval unknown", "；中断的时段未知") if qualifier else ""
        lines.append(tr("  active time: ", "  工作时间：") + f"{qualifier}{float(usage.get('active_elapsed_s') or 0):.1f}s{suffix}")
    items = [it for it in (goal.get("checklist") or [])
             if isinstance(it, dict)]
    if items:
        done = sum(1 for it in items if it.get("done"))
        lines.append(tr("  checklist: ", "  清单：") + f"{done}/{len(items)}")
        lines.extend(f"  [ ] {it.get('text')}" for it in items
                     if not it.get("done"))
    if goal.get("deadline_at"):
        import time
        left = max(0.0, float(goal["deadline_at"]) - time.time())
        hours, minutes = int(left // 3600), int(left % 3600 // 60)
        lines.append(tr(f"  deadline: {hours}h {minutes:02d}m left", f"  截止时间：还剩 {hours} 小时 {minutes} 分钟"))
    if goal.get("phase") == "resting" and isinstance(goal.get("rest"), dict):
        import time
        left = max(0.0, float(goal["rest"].get("until") or 0) - time.time())
        why = f" ({goal['rest']['reason']})" if goal["rest"].get("reason") else ""
        lines.append(tr("  waiting for ", "  等待：") + str(goal["rest"].get("reason") or "") if "verify" in goal["rest"] else
                     tr(f"  resting: wakes in {int(left // 60)}m{why}", f"  休息中：{int(left // 60)} 分钟后继续{why}"))
    if goal.get("last_reason"):
        lines.append(tr("  last reason: ", "  最近的原因：") + _reason(goal))
    return "\n".join(lines)


_STATUS_ZH = {
    "refining": "完善中", "active": "进行中", "running": "执行中", "evaluating": "判定中", "paused": "已暂停",
    "paused_recoverable": "已暂停", "waiting_user": "等待回答", "waiting_external": "等待外部事件", "blocked": "已阻塞",
    "stalled": "无进展", "budget_exhausted": "预算已用尽", "achieved": "已达成", "impossible": "当前约束下不可完成",
    "failed": "执行失败", "cancelled": "已终止", "cleared": "已清除",
}


def _status_word(status: object) -> str:
    return tr(str(status), _STATUS_ZH.get(str(status), str(status)))


def _reason(goal: dict) -> str:
    """The stored ``last_reason``, which is English, in the reader's language where it is one of OpenProgram's own."""
    raw = str(goal["last_reason"])
    if current() != "zh":
        return raw
    if goal.get("status") == "budget_exhausted":
        return {"tokens": "已达到 token 上限", "deadline": "已到截止时间", "elapsed_time": "已达到时间上限",
                "elapsed_time_unknown": "中断时段的执行时间未知，无法核实时间上限", "cost": "已达到费用上限"}.get(raw, raw)
    if goal.get("status") == "cancelled":
        return "你取消了 Goal。" if raw == "Goal cancelled by the user." else raw
    if goal.get("pause_reason") == "idle":
        return f"连续 {raw.split(' ')[0]} 个自动轮次没有调用任何工具"
    if goal.get("pause_reason") == "verification_repeated":
        from .chat import repeated_reason_zh
        return repeated_reason_zh(raw)
    return {
        "user": "你暂停了 Goal。", "edited": "目标已修改，继续后按新版本执行。", "plan_mode": "Plan 模式下 Goal 不会自动继续",
        "conversation_archived": "对话已归档。取消归档后 Goal 会继续。", "always_on_off": "常驻已关闭。重新开启后 Goal 会继续。",
        "completion_reported": "Agent 报告目标已完成。请检查结果，然后清除 Goal；如果还有工作，请继续它。",
        "restart_policy": "自动重启已关闭，或已超过它的期限",
        "restart_provenance_unknown": "这个 Goal 缺少上次运行位置的记录，请手动继续",
    }.get(str(goal.get("pause_reason") or ""), raw)


def goal_builtin_handler(session_ctx: dict, raw_args: str) -> dict:
    """``register_builtin`` handler contract: ``(session_ctx, raw_args)
    -> result dict``. Hosts read ``text`` for display and ``send_text``
    to launch the first turn; ``starts_goal`` says that turn's message sets
    the Goal."""
    return _goal.handle_goal_command(
        str((session_ctx or {}).get("session_id") or ""), raw_args or "")
