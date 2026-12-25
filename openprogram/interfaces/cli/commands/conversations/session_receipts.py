"""Validate Worker replies before a session command can report success."""
from __future__ import annotations

from functools import wraps
from typing import Any

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import worker_client
from openprogram.interfaces.cli.commands._output import emit_error
from openprogram.runtime.conversation.peer_agents.addressing import literal_target


class WorkerError(RuntimeError):
    """The Worker refused an operation or its result cannot be confirmed."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def report_errors(command=None, *, exit_on_error=False):
    """Map a Worker failure to the command's output format and a nonzero exit."""
    if command is None:
        return lambda fn: report_errors(fn, exit_on_error=exit_on_error)

    @wraps(command)
    def run(*args, **kwargs):
        try:
            return command(*args, **kwargs)
        except WorkerError as exc:
            options = args[0] if args else kwargs.get("args")
            as_json = kwargs.get("as_json") or getattr(options, "json", False) or (
                getattr(options, "send_output_format", None) in ("json", "stream-json")
            )
            code = emit_error(str(exc), as_json=as_json)
            if exit_on_error:
                raise SystemExit(code) from exc
            return code

    return run


def _id(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _session(payload: dict, target: str, *, key: str = "session_id") -> bool:
    sid = payload.get(key)
    if not _id(sid) or literal_target(target) == "execution":
        return False
    if sid == target.partition(":")[0]:
        return True
    return literal_target(target) is None and payload.get("resolved_alias") == target


def _rows(rows: Any) -> bool:
    return isinstance(rows, list) and all(isinstance(row, dict) for row in rows)


def _addressed_session(p: dict, target: str, key: str) -> bool:
    if not _session(p, target, key=key):
        return False
    # SID:HEAD follows its branch as it advances. A title containing a colon
    # can still resolve to a whole conversation with no messages yet.
    if ":" in target and p[key] == target.partition(":")[0]:
        return _id(p.get("head_id"))
    return p.get("head_id") is None or _id(p["head_id"])


def _send(p: dict, target: str, wait: bool) -> bool:
    if not (_addressed_session(p, target, "target_session_id") and _id(p.get("execution_id"))):
        return False
    status = p.get("status")
    if (status == "steering" or p.get("steered")) and not _id(p.get("command_id")):
        return False
    if not wait:
        return status in ("queued", "delivered", "steering") and not p.get("failed") and not p.get("timed_out")
    if status == "timeout":
        return p.get("timed_out") is True
    if status in ("failed", "stopped", "cancelled", "interrupted"):
        return p.get("failed") is True
    return status == "replied" and isinstance(p.get("reply"), str) and not p.get("failed") and not p.get("timed_out")


def _read(p: dict, target: str, pinned_head: str | None) -> bool:
    if pinned_head is not None and (p.get("kind") != "transcript" or p.get("head_id") != pinned_head.strip()):
        return False
    if p.get("kind") == "transcript":
        return (_addressed_session(p, target, "session_id") and p.get("status") in ("busy", "idle")
                and isinstance(p.get("transcript"), str))
    if not _execution(p, target) or not isinstance(p.get("output"), str):
        return False
    status = p.get("status")
    if status in ("pending", "queued", "running", "pausing", "paused", "cancelling", "reconciliation_required"):
        return p.get("terminal") is False and p.get("failed") is (status == "reconciliation_required")
    return (status in ("completed", "cancelled", "interrupted", "failed", "errored", "stopped")
            and p.get("terminal") is True and p.get("failed") is (status != "completed"))


def _execution(p: dict, target: str) -> bool:
    return (literal_target(target) != "session" and ":" not in target and p.get("kind") == "execution"
            and p.get("execution_id") == target and _id(p.get("session_id")))


def _scope(p: dict, target: str) -> bool:
    if p.get("kind") == "execution":
        return _execution(p, target)
    if not _session(p, target):
        return False
    if p.get("kind") == "branch":
        return _id(p.get("head_id")) and (":" in target or p.get("resolved_alias") == target)
    return p.get("kind") == "session" and (":" not in target or p.get("resolved_alias") == target)


def _watch(p: dict, target: str) -> bool:
    status = p.get("status")
    if not _scope(p, target) or p.get("timed_out") is not (status == "timeout"):
        return False
    if status == "timeout":
        return True
    if status == "needs_input":
        return _id(p.get("question")) and not p.get("failed")
    if status != "idle":
        return False
    if p.get("kind") == "execution":
        terminal = p.get("job_status") or p.get("execution_status")
        if terminal in ("cancelled", "interrupted", "failed", "errored", "stopped"):
            return p.get("failed") is True
        if terminal != "completed" or p.get("failed") is not False:
            return False
    return isinstance(p.get("reply"), str)


def _stop(p: dict, target: str, archive: bool) -> bool:
    if not _scope(p, target) or not isinstance(p.get("archived"), bool) or (archive and not p["archived"]):
        return False
    if "discarded_inbox" in p and (type(p["discarded_inbox"]) is not int or p["discarded_inbox"] < 0):
        return False
    if p.get("kind") == "execution":
        return isinstance(p.get("stopped"), bool)
    return type(p.get("stopped_count")) is int and p["stopped_count"] >= 0


def _valid(action: str, p: dict, target: str, request: dict) -> bool:
    if action in ("send", "watch", "stop", "read"):
        if p.get("error") and not p.get("failed") and action != "read":
            return False
        if p.get("ok") is not True and not (
            action == "send" and p.get("ok") is False and p.get("status") == "failed" and p.get("failed") is True
        ):
            return False
        if any(key in p and not isinstance(p[key], bool) for key in ("failed", "timed_out")):
            return False
        if action == "send":
            return _send(p, target, request["wait"])
        if action == "read":
            return _read(p, target, request.get("head_id"))
        if action == "watch":
            return _watch(p, target)
        return _stop(p, target, request["archive"])
    if p.get("ok", True) is not True or p.get("failed") or p.get("error"):
        return False
    if action == "list":
        return _rows(p.get("sessions")) and all(_id(row.get("id")) for row in p["sessions"])
    if action == "new":
        return _id(p.get("id"))
    if action == "import":
        results = p.get("results")
        return _rows(results) and bool(results) and len(results) == len(request.get("paths") or request["ids"]) and all(
            row.get("status") in ("created", "appended", "unchanged", "empty", "failed") and
            isinstance(row.get("title"), str) and
            (row["status"] not in ("created", "appended") or type(row.get("turns_added")) is int)
            for row in results
        )
    if not _session(p, target):
        return False
    if action == "branches":
        return _rows(p.get("branches"))
    if action == "update":
        return isinstance(p.get("changes"), list) and all(_id(item) for item in p["changes"])
    if action == "merge":
        return p.get("failed") is False and _id(p.get("target_assistant_id"))
    if action == "delete":
        return p.get("deleted") is True
    if action in ("archive", "unarchive"):
        return p.get("archived") is (action == "archive")
    return False


def checked(action: str, code: int, payload: Any, *, target: str = "", request: dict | None = None) -> dict:
    """A failed HTTP attempt never means the profile is offline."""
    error = payload.get("error") if isinstance(payload, dict) else None
    told = tr(error, worker_client.problem(payload)) if error else error
    if code == 404 and action == "delete":
        raise WorkerError(tr(f"Session {target!r} not found", f"没有对话 {target!r}"), code)
    if 400 <= code < 500 or (code == 200 and error and payload.get("ok") is False and not payload.get("failed")):
        raise WorkerError(str(told or tr(f"Worker refused {action} (HTTP {code}).",
                                          f"Worker 拒绝了 {action}（HTTP {code}）。")), code)
    if code != 200 or not isinstance(payload, dict) or not _valid(action, payload, target.strip(), request or {}):
        detail = f" (HTTP {code})" if code else ""
        reason = f" {told}" if code >= 500 and isinstance(error, str) and "unconfirmed" not in error else ""
        raise WorkerError(tr(f"Worker {action} outcome unconfirmed{detail}.{reason} Check the session before retrying.",
                             f"无法确认 Worker 的 {action} 是否完成{f'（HTTP {code}）' if code else ''}。"
                             f"{reason.strip() + ' ' if reason else ''}重试之前请先查看对话。"), code)
    return payload
