"""Named live tasks. The voice model separates independent goals and addresses corrections by ID."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

TOOL = {
    "type": "function", "name": "manage_tasks",
    "description": (
        "Start independent, longer tasks together or alongside existing work. Give each a short unique label, "
        "its own complete instruction including relevant constraints and the app if known. Returns IDs immediately. "
        "List for progress. Pause/resume/cancel/update one exact task by ID or label. Never guess the target. "
        "Use update with prompt for corrections. A pause stops at the next action boundary."
    ),
    "parameters": {"type": "object", "required": ["action"], "properties": {
        "action": {"type": "string", "enum": ["start", "list", "pause", "resume", "cancel", "update"]},
        "tasks": {"type": "array", "items": {"type": "object", "required": ["label", "prompt"], "properties": {
            "label": {"type": "string"}, "prompt": {"type": "string"}, "app": {"type": "string"},
        }}},
        "task": {"type": "string"}, "prompt": {"type": "string"},
    }},
}


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"expected 1–{limit} characters")
    return value.strip()


@dataclass(frozen=True)
class Instruction:
    label: str
    prompt: str
    app: str


def batch(items: Any, active: list) -> list[Instruction]:
    """Validate the entire batch before starting any part of it."""
    if not isinstance(items, list) or not items:
        raise ValueError("expected at least one task")
    labels = {job.label.casefold() for job in active}
    apps = {app for job in active for app in job.apps}
    prompts = {job.text.strip() for job in active}
    result = []
    for row in items:
        if not isinstance(row, dict):
            raise ValueError("expected a task")
        label, prompt = _text(row.get("label"), 60), _text(row.get("prompt"), 4000)
        app = _text(row["app"], 150) if row.get("app") else ""
        if label.casefold() in labels or prompt in prompts:
            raise ValueError("duplicate task or label, list the tasks first")
        if app and app.casefold() in apps:
            raise ValueError(f"{app} already has a task. Update that task or wait for it.")
        result.append(Instruction(label, prompt, app))
        labels.add(label.casefold())
        prompts.add(prompt)
        if app:
            apps.add(app.casefold())
    return result


def select(active: list, target: Any):
    name = _text(target, 150).casefold()
    for job in active:
        if name == job.id:
            return job
    matches = [job for job in active if name in {job.label.casefold(), *job.apps}]
    if len(matches) != 1:
        raise ValueError("unknown or ambiguous task. List tasks and choose one ID.")
    return matches[0]


def control(active: list, args: dict[str, Any]):
    job = select(active, args.get("task"))
    action = args.get("action")
    if job._stopping:
        raise ValueError("task is stopping")
    if action == "update":
        if job.direct:
            raise ValueError("a single direct call cannot be edited. Check the outcome before another call.")
        if not job.steer(_text(args.get("prompt"), 4000)):
            raise ValueError("task already finished")
        job.release(steered=True)
    elif action == "cancel":
        job.stop()
    elif action in ("pause", "resume"):
        if job.direct:
            raise ValueError("a single tool call has no further steps to pause. Check its outcome or request cancellation.")
        job.set_paused(action == "pause")
    else:
        raise ValueError("unknown task action")
    return job


# Typed input and the speech-to-text fallback have no realtime tools. Only explicit
# controls and parallel requests are intercepted. Corrections otherwise keep their
# normal conversational meaning.
_COMMANDS = {"暂停": "pause", "继续": "resume", "恢复": "resume", "取消": "cancel", "停止": "cancel",
             "pause": "pause", "resume": "resume", "cancel": "cancel", "stop": "cancel"}


def explicit(text: str, active: list) -> dict | None:
    words = text.strip().rstrip("。！？.!?")
    if words.casefold() in ("列出任务", "任务进度", "有哪些任务", "list tasks", "task status"):
        return {"action": "list"}
    matched = re.fullmatch(r"(暂停|继续|恢复|取消|停止)\s*(?:任务\s*)?(.+?)|"
                           r"(pause|resume|cancel|stop)\s+(?:task\s+)?(.+)", words, re.I)
    if matched:
        verb, target = matched[1] or matched[3], matched[2] or matched[4]
        if "任务" not in words and " task " not in words.casefold():
            if not any(target.casefold() in {job.id, job.label.casefold(), *job.apps} for job in active):
                return None
        return {"action": _COMMANDS[verb.casefold()], "task": target.removesuffix("任务").strip()}
    if change := re.fullmatch(r"(?:修改任务|update task\s+)([^，,:：]+)[，,:：]\s*(.+)", words, re.I):
        return {"action": "update", "task": change[1], "prompt": change[2]}
    return None


def parallel(text: str) -> dict | None:
    # A natural-language qualifier can bind to every clause. Never separate
    # them on punctuation or on "同时". Only an explicit task list is split.
    match = re.fullmatch(r"(?:并行任务|parallel tasks)\s*[:：]\s*(.+)", text, flags=re.I)
    if not match or "|" not in match[1]:
        return None
    return {"action": "start", "tasks": [
        {"label": item.strip()[:40], "prompt": item.strip()} for item in match[1].split("|")]}
