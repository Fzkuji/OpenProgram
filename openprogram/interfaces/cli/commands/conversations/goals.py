"""``openprogram goals <verb>`` CLI commands."""
from __future__ import annotations

from typing import Any

from openprogram.interfaces.cli.commands._output import emit_error, emit_json


def _worker_goal_request(method: str, session_id: str, body: dict | None = None) -> tuple[int, Any] | None:
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint

    try:
        resolve_backend_endpoint()
    except OwnerAuthError:
        return None
    from openprogram.interfaces.cli.commands.conversations.execution import _worker_request
    return _worker_request(method, f"/api/sessions/{session_id}/goal", body)


def _print_goal(proj: dict[str, Any], *, as_json: bool) -> int:
    if as_json:
        emit_json(proj)
        return 0
    print(f"Session:   {proj.get('session_id', '-')}")
    print(f"Status:    {proj.get('status', '-')} (phase={proj.get('phase', '-')})")
    print(f"Objective: {proj.get('text') or '-'}")
    budget = proj.get("budget") or {}
    if budget:
        print(f"Budget:    tokens={budget.get('max_tokens')}  elapsed_s={budget.get('max_elapsed_s')}  cost_usd={budget.get('max_cost_usd')}")
    if proj.get("last_reason"):
        print(f"Reason:    {proj['last_reason']}")
    return 0


def _cmd_show(session_id: str, *, as_json: bool = False) -> int:
    worker_res = _worker_goal_request("GET", session_id)
    if worker_res is not None:
        status_code, payload = worker_res
        if status_code == 200 and isinstance(payload, dict):
            return _print_goal(payload, as_json=as_json)
        if status_code == 404:
            return emit_error(f"No goal for session {session_id!r}", as_json=as_json)
        return emit_error(f"Worker error ({status_code}): {payload}", as_json=as_json)

    import openprogram.programs.tools.planning.goal as goal_mod

    goal = goal_mod.load_goal(session_id)
    if not goal:
        return emit_error(f"No goal for session {session_id!r}", as_json=as_json)
    return _print_goal(goal_mod.goal_projection(goal, session_id), as_json=as_json)


def _cmd_start(
    session_id: str,
    objective: str,
    *,
    max_tokens: int | None = None,
    max_elapsed: float | None = None,
    max_cost: float | None = None,
    as_json: bool = False,
) -> int:
    import openprogram.programs.tools.planning.goal as goal_mod
    from openprogram.programs.tools.planning.goal import chat as goal_chat

    try:
        goal = goal_chat.create(
            session_id,
            objective,
            token_budget=max_tokens,
            max_elapsed_s=max_elapsed,
            max_cost_usd=max_cost,
            origin="cli",
        )
    except ValueError as exc:
        return emit_error(str(exc), as_json=as_json)
    return _print_goal(goal_mod.goal_projection(goal, session_id), as_json=as_json)


def _cmd_action(session_id: str, action: str, *, extra: dict[str, Any] | None = None, as_json: bool = False) -> int:
    body = {"action": action, **(extra or {})}
    worker_res = _worker_goal_request("POST", session_id, body)
    if worker_res is not None:
        status_code, payload = worker_res
        if status_code == 200 and isinstance(payload, dict):
            return _print_goal(payload, as_json=as_json)
        msg = payload.get("error") if isinstance(payload, dict) else payload
        return emit_error(f"Worker error ({status_code}): {msg}", as_json=as_json)

    import openprogram.programs.tools.planning.goal as goal_mod
    from openprogram.programs.tools.planning.goal import chat as goal_chat

    try:
        if action == "resume":
            goal = goal_chat.resume(session_id)
        else:
            goal = goal_mod.apply_goal_action(session_id, action, **(extra or {}))
    except Exception as exc:
        return emit_error(str(exc), as_json=as_json)
    return _print_goal(goal_mod.goal_projection(goal, session_id), as_json=as_json)


def dispatch_goals(args, parser) -> int:
    verb = getattr(args, "goals_verb", None)
    as_json = bool(getattr(args, "json", False))
    if verb == "show":
        return _cmd_show(args.session_id, as_json=as_json)
    if verb == "start":
        return _cmd_start(
            args.session_id,
            args.objective,
            max_tokens=getattr(args, "max_tokens", None),
            max_elapsed=getattr(args, "max_elapsed", None),
            max_cost=getattr(args, "max_cost", None),
            as_json=as_json,
        )
    if verb in ("pause", "resume", "stop", "cancel", "clear"):
        return _cmd_action(args.session_id, verb, as_json=as_json)
    if verb == "edit":
        return _cmd_action(args.session_id, "edit", extra={"prompt": args.prompt}, as_json=as_json)
    if verb == "budget":
        extra: dict[str, Any] = {}
        if getattr(args, "max_tokens", None) is not None:
            extra["max_tokens"] = args.max_tokens
        if getattr(args, "max_elapsed", None) is not None:
            extra["max_elapsed_s"] = args.max_elapsed
        if getattr(args, "max_cost", None) is not None:
            extra["max_cost_usd"] = args.max_cost
        if not extra:
            return emit_error("Pass at least one of --max-tokens, --max-elapsed, or --max-cost", as_json=as_json, code=2)
        return _cmd_action(args.session_id, "budget", extra=extra, as_json=as_json)
    parser.print_commands()
    return 2
