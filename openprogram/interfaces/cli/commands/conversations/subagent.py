"""``openprogram subagent`` — spawn, inspect, cancel, or merge agent branches.

These commands invoke ``run_agent_turn`` / ``process_merge_turn``
directly against the in-process ``SessionStore`` singleton — no WS, no
webui. Useful for scripting batch agent fan-out from CI / shell
pipelines.

Same-session multi-agent model: every spawn lands as a branch (or
new root) inside the target session's git repo. A spawn is a sibling
branch, and a merge folds N spawned branches back into one turn.

Output is JSON for easy piping; ``--json=false`` prints a human-readable
summary instead.
"""
from __future__ import annotations

import json
import sys
from typing import Any

from openprogram.host._platform.language import said, speaking, tr


def _print_resource(payload: dict[str, Any]) -> None:
    resource = payload.get("resource") or {}
    print(tr("Execution: ", "执行：") + str(payload.get("execution_id", payload.get("job_id", "-"))))
    print(tr("Status: ", "状态：") + str(payload.get("status", "-")))
    print(tr("Resource state: ", "资源状态：") + str(resource.get("resource_state", "untracked")))
    print(tr("Resource: ", "资源：") + json.dumps(resource, ensure_ascii=False, default=str))


def _print(payload: Any, *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, default=str, indent=2))
        return
    if isinstance(payload, list):
        for index, item in enumerate(payload):
            if index:
                print()
            _print(item, as_json=False)
        return
    if isinstance(payload, dict) and payload.get("job_id") and "resource" in payload:
        _print_resource(payload)
        return
    if payload.get("error"):
        print(tr("error: ", "错误：") + str(payload["error"]), file=sys.stderr)
    for k, v in payload.items():
        if k == "error":
            continue
        if isinstance(v, list):
            print(f"{k}:")
            for item in v:
                print(f"  - {item}")
        else:
            print(f"{k}: {v}")


def _refuse(en: str, zh: str, *, as_json: bool) -> int:
    """Say why a command cannot run. ``spawn`` and ``merge`` write JSON without being
    asked for it, so the sentence in it is chosen here and not by the command line."""
    _print({"error": en if as_json else tr(en, zh)}, as_json=as_json)
    return 2


def _resource_payload(runner: Any, job_id: str) -> dict[str, Any] | None:
    view = runner.get_job_resource_view(job_id)
    if view is not None:
        return view.to_dict()
    job = runner.get_job(job_id)
    if job is None:
        return None
    return {
        "job_id": job_id,
        "execution_id": job_id,
        "status": getattr(job, "status", None) or "unknown",
        "resource": None,
    }


def _cmd_subagent_list(session: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.jobs import get_runner

    runner = get_runner()
    payload = [
        view
        for job in runner.list_jobs(session)
        if (view := _resource_payload(runner, job.id)) is not None
    ]
    _print(payload, as_json=as_json)
    return 0


def _cmd_subagent_show(job_id: str, *, as_json: bool = False) -> int:
    from openprogram.runtime.jobs import get_runner

    payload = _resource_payload(get_runner(), job_id)
    if payload is None:
        return _refuse(f"unknown job: {job_id}", f"没有后台任务：{job_id}", as_json=as_json)
    _print(payload, as_json=as_json)
    return 0


def _cmd_subagent_spawn(
    session: str,
    prompt: str,
    *,
    parent_msg: str | None = None,
    label: str | None = None,
    agent_id: str = "main",
    context: str = "inherit",
    as_json: bool = True,
) -> int:
    """Spawn an agent in ``session``.

    ``context="inherit"`` (default): the new agent forks off
    ``parent_msg`` (or the session HEAD if omitted) and inherits the
    conversation chain. Reply is a sibling branch in the same session.

    ``context="clean"``: the new agent starts at a NEW root inside
    the same session. It sees only the prompt; the reply becomes an
    independent DAG tree alongside the original conversation.
    """
    from openprogram.interfaces.server.routes.sessions import _session_meta
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.peer_agents.sub_agent_run import run_agent_turn

    db = default_db()
    sess = _session_meta(db, session) if session else None
    if sess is None:
        return _refuse(f"unknown session: {session}", f"没有对话：{session}", as_json=as_json)

    raw = (context or "inherit").strip().lower() or "inherit"
    # Accept legacy mode names: inline → inherit, detached → clean.
    if raw in ("detached", "clean"):
        ctx = "clean"
    elif raw in ("inline", "inherit"):
        ctx = "inherit"
    else:
        return _refuse(f"unknown context {context!r}", f"未知的 context {context!r}", as_json=as_json)

    if ctx == "inherit":
        branch_from = parent_msg or sess.get("head_id")
        if not branch_from:
            return _refuse(
                f"session {session} has no head_id and no --parent-msg "
                "was given; nothing to spawn from in inherit mode",
                f"对话 {session} 没有 head_id，也没有指定 --parent-msg；inherit 模式没有可以继承的起点",
                as_json=as_json,
            )
    else:
        branch_from = None  # clean root

    result = run_agent_turn(
        session_id=session,
        prompt=prompt,
        agent_id=agent_id,
        branch_from=branch_from,
        label=label,
    )
    out = {
        "context": ctx,
        "head_id": result.head_id,
        "final_text": result.final_text,
        "failed": result.failed,
        "error": result.error,
    }
    _print(out, as_json=as_json)
    return 1 if result.failed else 0


def _resolve_base_peer(
    base_spec: int | str | None,
    raw_tokens: list[str],
    peers: list[dict[str, Any]],
) -> tuple[int | None, str | None]:
    if base_spec is None or base_spec == "":
        return None, None
    idx: int | None = None
    if isinstance(base_spec, int) and not isinstance(base_spec, bool):
        idx = base_spec
    elif isinstance(base_spec, str) and base_spec.strip().isdigit():
        idx = int(base_spec.strip())
    elif isinstance(base_spec, str):
        needle = base_spec.strip()
        idx = next(
            (
                i for i, (tok, p) in enumerate(zip(raw_tokens, peers))
                if tok == needle
                or p["session_id"] == needle
                or f"{p['session_id']}:{p.get('head_id') or ''}" == needle
            ),
            None,
        )
        if idx is None:
            return None, tr(f"--base {needle!r} does not match a peer index or peer address",
                            f"--base {needle!r} 不是对等分支的索引或地址")
    if idx is not None and not (0 <= idx < len(peers)):
        return None, tr(f"--base index {idx} out of range (0..{len(peers) - 1})",
                        f"--base 索引 {idx} 超出范围（0..{len(peers) - 1}）")
    return idx, None


def run_merge_via_worker_or_local(
    *,
    target: str,
    branches: list[str],
    message: str,
    agent_id: str = "main",
    base_spec: int | str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run a cross-session/branch merge via the live Worker when up, with local fallback."""
    from openprogram.interfaces.cli.commands.conversations.session_receipts import WorkerError
    from openprogram.interfaces.cli.commands.conversations.sessions import _session_http, _try_worker_endpoint

    clean_branches = [str(b).strip() for b in (branches or []) if str(b or "").strip()]
    if not clean_branches:
        return 2, {"error": tr("no branches given", "没有指定分支")}

    try:
        endpoint = _try_worker_endpoint()
        if endpoint is not None:
            result = _session_http(
                endpoint,
                "POST",
                "/api/sessions/cross/merge",
                {
                    "target": target,
                    "peers": clean_branches,
                    "message": message,
                    "agent_id": agent_id,
                    "base": base_spec,
                },
                target=target, timeout=600.0,
            )
            return 0, result
    except WorkerError as exc:
        return (2 if exc.status in (400, 404) else 1), {"error": str(exc)}

    from openprogram.interfaces.server.routes.sessions import (
        _session_meta,
        resolve_cross_target,
        resolve_session_by_id_or_title,
    )
    from openprogram.runtime.context.session_database import default_db
    from openprogram.runtime.conversation.peer_agents.merge import process_merge_turn

    db = default_db()
    target_row, t_err = resolve_session_by_id_or_title(db, target, include_archived=True)
    if t_err or target_row is None:
        return 2, {"error": tr(f"unknown target session: {target}", f"没有目标对话：{target}")}
    target_sid = str(target_row["id"])

    peers: list[dict[str, Any]] = []
    for token in clean_branches:
        if ":" in token:
            sid, head_id = token.split(":", 1)
            if _session_meta(db, sid.strip()) is not None:
                peers.append({"session_id": sid.strip(), "head_id": head_id.strip() or None})
                continue
        if _session_meta(db, token) is not None:
            peers.append({"session_id": token, "head_id": None})
            continue
        p_sid, p_tip, p_err = resolve_cross_target(db, token, target_sid, allow_archived=True)
        if p_err or not p_sid:
            return 2, {"error": said(p_err or "") or tr(f"unknown peer branch: {token}", f"没有对等分支：{token}")}
        peers.append({"session_id": p_sid, "head_id": p_tip or None})

    base_idx, base_err = _resolve_base_peer(base_spec, clean_branches, peers)
    if base_err:
        return 2, {"error": base_err}

    result = process_merge_turn(
        target_session_id=target_sid,
        peers=peers,
        message=message,
        agent_id=agent_id,
        base_peer=base_idx,
    )
    out = {
        "session_id": target_sid,
        "target_assistant_id": result.target_assistant_id,
        "merged_from": result.merged_from,
        "final_text": result.final_text,
        "failed": result.failed,
        "error": result.error,
        "base_branch": result.base_peer,
    }
    return (1 if result.failed else 0), out


def _cmd_subagent_merge(
    target: str,
    branches: list[str],
    message: str,
    *,
    agent_id: str = "main",
    base_branch: int | None = None,
    as_json: bool = True,
) -> int:
    """Merge ``branches`` onto ``target`` with the given instruction.

    Routes through the live Worker when running so open Desktop App windows
    update immediately, falling back to local ``process_merge_turn`` when
    the Worker is stopped."""
    with speaking("en" if as_json else None):
        code, out = run_merge_via_worker_or_local(
            target=target,
            branches=branches,
            message=message,
            agent_id=agent_id,
            base_spec=base_branch,
        )
    _print(out, as_json=as_json)
    return code
