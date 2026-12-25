"""CLI job resource views, logs, and cancellation."""
from __future__ import annotations

import json

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import worker_client
from openprogram.interfaces.cli.commands._output import emit_error, emit_json


def job_resource_payload(
    *, session_id: str | None = None, job_id: str | None = None,
) -> dict:
    from openprogram.runtime.jobs import get_runner

    runner = get_runner()
    if job_id is not None:
        job = runner.get_job(job_id)
        view = runner.get_job_resource_view(job_id) if job is not None else None
        return {"job": view.to_dict() if view is not None else None}
    jobs = runner.list_jobs(session_id, limit=50)
    return {
        "jobs": [
            view.to_dict()
            for job in jobs
            if (view := runner.get_job_resource_view(job.id)) is not None
        ],
    }


def _format_view(view: dict) -> str:
    resource = view.get("resource") or {}
    execution = view.get("execution") or {}
    limits = resource.get("limits") or {}
    usage = resource.get("usage") or {}
    lines = [
        f"{view.get('execution_id') or view.get('job_id', '?')}  {view.get('status', '?')}  "
        f"resource={resource.get('resource_state', '?')}",
        f"  reason={execution.get('reason_code') or '-'}",
        f"  limits={json.dumps(limits, ensure_ascii=False, sort_keys=True)}",
        f"  usage={json.dumps(usage, ensure_ascii=False, sort_keys=True)}",
        f"  cursor={json.dumps(view.get('event_cursor') or {}, ensure_ascii=False, sort_keys=True)}",
    ]
    return "\n".join(lines)


def _print_payload(payload: dict, *, as_json: bool) -> int:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
        return 0
    views = payload.get("jobs")
    if views is None:
        views = [payload["job"]] if payload.get("job") is not None else []
    print("\n\n".join(_format_view(view) for view in views) or tr("No jobs.", "没有后台任务。"))
    return 0


def _cmd_jobs_list(session_id: str | None = None, *, as_json: bool = False) -> int:
    return _print_payload(
        job_resource_payload(session_id=session_id), as_json=as_json,
    )


def _cmd_jobs_get(job_id: str, *, as_json: bool = False) -> int:
    return _print_payload(job_resource_payload(job_id=job_id), as_json=as_json)


def _cmd_jobs_cancel(
    job_id: str, *, reason: str | None = None, as_json: bool = False,
) -> int:
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.jobs import get_runner

    runner = get_runner()
    job = runner.get_job(job_id)
    record = default_store().get_execution(job_id)
    if job is None and record is None:
        return emit_error(tr(f"Job {job_id!r} not found", f"没有后台任务 {job_id!r}"), as_json=as_json)

    try:
        resolve_backend_endpoint()
    except OwnerAuthError:
        cancelled = runner.cancel_execution(job_id, reason=reason)
        if cancelled is None:
            return emit_error(tr(f"Could not cancel job {job_id!r}", f"无法取消后台任务 {job_id!r}"), as_json=as_json)
        status_val = getattr(getattr(cancelled, "status", None), "value", None) or str(getattr(cancelled, "status", "cancelled"))
        payload = {"job_id": job_id, "status": status_val, "via": "local", "reason": reason}
        if as_json:
            emit_json(payload)
        else:
            print(tr(f"Cancelled job {job_id} ({status_val})", f"已取消后台任务 {job_id}（{status_val}）"))
        return 0

    import uuid
    from openprogram.interfaces.cli.commands.conversations.execution import _worker_request

    expected_version = getattr(record, "status_version", None)
    if expected_version is None and job is not None:
        view = runner.get_job_resource_view(job_id)
        if view is not None:
            expected_version = view.to_dict().get("status_version")
    status_code, resp = _worker_request(
        "POST",
        "/api/execution/cancel",
        {
            "type": "execution.command",
            "action": "execution.cancel",
            "command_id": f"cli-jobs-cancel-{uuid.uuid4().hex}",
            "execution_id": job_id,
            "expected_version": int(expected_version or 1),
            "payload": {"reason": reason} if reason else {},
        },
    )
    if status_code >= 400:
        detail = resp.get("error") if isinstance(resp, dict) else resp
        return emit_error(tr(f"Worker refused cancel ({status_code}): {detail}",
                             f"Worker 拒绝了取消请求（{status_code}）：{worker_client.problem(resp, str(detail))}"), as_json=as_json)
    if as_json:
        emit_json({"job_id": job_id, "via": "worker", **(resp if isinstance(resp, dict) else {"response": resp})})
    else:
        print(tr(f"Cancelled job {job_id} via worker", f"已通过 Worker 取消后台任务 {job_id}"))
    return 0


def _cmd_jobs_logs(
    job_id: str, *, after: int = 0, as_json: bool = False,
) -> int:
    from openprogram.runtime.execution import default_store
    from openprogram.runtime.execution.projections.public import public_event

    store = default_store()
    record = store.get_execution(job_id)
    if record is None:
        return emit_error(tr(f"Job {job_id!r} not found", f"没有后台任务 {job_id!r}"), as_json=as_json)

    replay = store.read_event_replay(job_id, after_sequence=after, include_events=True)
    raw_events = getattr(replay, "events", None) or []
    events = [public_event(ev) for ev in raw_events]
    if as_json:
        emit_json({
            "job_id": job_id,
            "status": getattr(getattr(record, "status", None), "value", None) or str(getattr(record, "status", "?")),
            "after_sequence": after,
            "latest_sequence": getattr(replay, "latest_sequence", after),
            "events": events,
        })
        return 0
    if not events:
        print(tr(f"No events for job {job_id} after sequence {after}.", f"后台任务 {job_id} 在序号 {after} 之后没有事件。"))
        return 0
    for ev in events:
        seq = ev.get("sequence", "?")
        kind = ev.get("event_type") or ev.get("type") or "event"
        detail = ev.get("summary") or ev.get("reason_code") or ev.get("status") or ""
        if not detail and isinstance(ev.get("payload"), dict):
            detail = json.dumps(ev["payload"], ensure_ascii=False)[:120]
        print(f"[{seq}] {kind}  {detail}".rstrip())
    return 0
