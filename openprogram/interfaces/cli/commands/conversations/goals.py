"""Control Goals through the verified Worker for the selected profile."""
from __future__ import annotations

from http.client import HTTPException
import math
from urllib.parse import quote
import uuid

from openprogram.interfaces.cli import worker_client
from openprogram.interfaces.cli.commands._output import emit_error, emit_json

_EXPECTED = ("goal_id", "revision", "run_id", "version")


def _request(endpoint, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    try:
        status, payload = worker_client.request(endpoint, method, path, body, exit_if_unreachable=False)
    except (HTTPException, OSError):
        return 0, {}
    return status, payload if isinstance(payload, dict) else {}


def _reason(status: int, payload: dict) -> str:
    if not status:
        return "No reply from the Worker. Check the Goal before taking further action."
    if status == 200:
        return "Invalid Worker reply. Check the Goal before taking further action."
    return f"Worker error ({status}): {payload.get('error') or 'Goal request failed'}"


def _cmd_start(endpoint, session_id: str, inputs: dict, key: str, *, as_json: bool) -> int:
    # One write owns both the limits and the first turn. Never issue another
    # start on an ambiguous reply, even if the Worker is reachable again.
    body = {"session_id": session_id, "client_request_id": key, "kwargs": inputs}
    status, payload = _request(endpoint, "POST", "/api/function/goal", body)
    result = {"session_id": session_id, "client_request_id": key}
    if payload.get("session_id", session_id) != session_id or payload.get("client_request_id", key) != key:
        # Do not associate another caller's execution with this request.
        payload = {"error": "Worker returned a receipt for a different request."}
    replay = status == 409 and payload.get("code") == "request_admitted"
    for field in ("code", "original_msg_id", "execution_id", "status", "status_version", "retry_after_ms"):
        if field in payload:
            result[field] = payload[field]
    msg_id = payload.get("original_msg_id" if replay else "msg_id")
    execution_id = payload.get("execution_id")
    if (
        (replay or (status == 200 and "error" not in payload and payload.get("session_id") == session_id))
        and isinstance(msg_id, str) and msg_id.strip()
        and isinstance(execution_id, str) and execution_id.strip()
    ):
        result["msg_id"] = msg_id
        if (replay or "status" in result) and result.get("status") not in (
            "queued", "running", "pausing", "paused", "completed",
        ):
            result["error"] = f"Execution status is {result.get('status') or 'unknown'}."
    else:
        result["error"] = _reason(status, payload)
    if as_json:
        emit_json(result)
    elif "error" in result:
        return emit_error(f"{result['error']} (client_request_id={key})")
    else:
        print(f"Session:   {session_id}")
        print(f"Execution: {execution_id} ({result.get('status', 'admitted')})")
        print(f"Request:   {key}")
    return int("error" in result)


def _projection(endpoint, session_id: str, action: dict | None = None, *, recover: bool = True) -> dict:
    path = f"/api/sessions/{quote(session_id, safe='')}/goal"
    if action is None and not recover:
        path += "?recover=false"
    status, data = _request(endpoint, "GET" if action is None else "POST", path, action)
    goal, execution = data.get("goal"), data.get("execution")
    if (
        status != 200 or "error" in data or not isinstance(goal, dict) or not goal.get("status")
        or not isinstance(execution, dict) or not execution.get("status")
        or not isinstance(data.get("controls"), dict)
        or any(item.get("session_id", session_id) != session_id for item in (data, goal, execution))
    ):
        raise ValueError(_reason(status, data))
    if action and action["expected"]["goal_id"] and goal.get("goal_id") != action["expected"]["goal_id"]:
        raise ValueError("Worker returned a different Goal. Check its current state.")
    if action and action["action"] == "resume":
        admission = data.get("admission")
        if (
            not isinstance(admission, dict) or admission.get("session_id") != session_id
            or not isinstance(admission.get("execution_id"), str) or not admission["execution_id"].strip()
            or not isinstance(admission.get("msg_id"), str) or not admission["msg_id"].strip()
            or any(item.get("execution_id", admission["execution_id"]) != admission["execution_id"]
                   for item in (goal, execution))
        ):
            raise ValueError("Worker did not confirm the resumed execution. Check the Goal before retrying.")
    return {**data, "session_id": session_id}


def _print_goal(proj: dict, *, as_json: bool) -> int:
    if as_json:
        emit_json(proj)
        return int(bool(proj.get("stop_error")))
    goal, execution = proj["goal"], proj["execution"]
    print(f"Session:   {proj['session_id']}")
    print(f"Status:    {goal['status']} (phase={goal.get('phase', '-')})")
    print(f"Objective: {goal.get('text') or '-'}")
    print(f"Execution: {execution['status']} {execution.get('execution_id') or ''}".rstrip())
    if isinstance(proj.get("admission"), dict) and proj["admission"].get("execution_id"):
        print(f"Admitted:  {proj['admission']['execution_id']}")
    controls = proj["controls"]
    actions = {"can_pause": "pause", "can_resume": "resume", "can_end": "cancel"}
    available = [name for flag, name in actions.items() if controls.get(flag) is True]
    if available:
        print("Controls:  " + ", ".join(available))
    budget = goal.get("budget")
    if isinstance(budget, dict):
        print("Budget:    " + "  ".join(f"{k}={v if v is not None else 'unlimited'}" for k, v in budget.items()))
    if goal.get("last_reason"):
        print(f"Reason:    {goal['last_reason']}")
    if proj.get("stop_error"):
        return emit_error(proj["stop_error"], hint=f"openprogram goals stop {proj['session_id']}")
    return 0


def dispatch_goals(args, parser) -> int:
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint

    verb = args.goals_verb
    if not verb:
        parser.print_commands()
        return 2
    as_json, sid = args.json, args.session_id
    if not sid or sid != sid.strip() or sid in {".", ".."} or "/" in sid or "\\" in sid:
        return emit_error("Invalid session ID", as_json=as_json, code=2)
    values = {}
    if verb in ("start", "budget"):
        limits = {"max_tokens": args.max_tokens, "max_elapsed_s": args.max_elapsed, "max_cost_usd": args.max_cost}
        for name, value in limits.items():
            if value is None:
                continue
            if value < 0 or (isinstance(value, float) and not math.isfinite(value)):
                return emit_error(f"{name} must be finite and nonnegative", as_json=as_json, code=2)
            values[name] = value
        if verb == "budget" and not values:
            return emit_error("Pass --max-tokens, --max-elapsed, or --max-cost", as_json=as_json, code=2)
    if verb == "start":
        key = args.client_request_id if args.client_request_id is not None else uuid.uuid4().hex
        if not key.strip() or len(key) > 128:
            return emit_error("Use a request ID of 1 to 128 characters", as_json=as_json, code=2)
        values["prompt"] = args.objective
    if verb == "edit":
        values["prompt"] = args.prompt
    try:
        endpoint = resolve_backend_endpoint()
    except OwnerAuthError:
        return emit_error("Cannot verify the selected profile’s Worker.", as_json=as_json)
    if verb == "start":
        return _cmd_start(endpoint, sid, values, key, as_json=as_json)
    try:
        projection = _projection(endpoint, sid, recover=verb == "show")
        if verb != "show":
            goal = projection["goal"]
            if not all(k in goal for k in _EXPECTED):
                return emit_error("Worker did not identify the current Goal version", as_json=as_json)
            expected = {k: goal[k] for k in _EXPECTED}
            projection = _projection(endpoint, sid, {"action": verb, "expected": expected, **values})
    except ValueError as exc:
        return emit_error(str(exc), as_json=as_json)
    return _print_goal(projection, as_json=as_json)
