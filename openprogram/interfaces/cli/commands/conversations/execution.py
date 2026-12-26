"""Control one execution through the default worker."""
from __future__ import annotations

import json
import sys
import uuid
from typing import Any, Optional

from openprogram.host._platform.language import tr
from openprogram.interfaces.cli import worker_client


_EXECUTION_CONTROL_PATHS = {
    "pause": "/api/execution/pause",
    "continue": "/api/execution/continue",
    "step": "/api/execution/step",
    "steer": "/api/execution/steer",
    "cancel": "/api/execution/cancel",
    "fork": "/api/execution/fork",
    "retry": "/api/execution/retry",
    "wait_answer": "/api/execution/wait/answer",
    "wait_decline": "/api/execution/wait/decline",
}


_require_backend_endpoint = worker_client.require_backend_endpoint


def _worker_request(method: str, path: str,
                    body: Optional[dict] = None) -> tuple[int, Any]:
    return worker_client.request(_require_backend_endpoint(), method, path, body)


def _cmd_execution_control(
    operation: str,
    execution_id: str,
    *,
    expected_version: int,
    command_id: str | None,
    payload: Optional[dict] = None,
) -> int:
    action = "execution.wait.answer" if operation == "wait_answer" else (
        "execution.wait.decline" if operation == "wait_decline" else f"execution.{operation}"
    )
    status, payload = _worker_request(
        "POST",
        _EXECUTION_CONTROL_PATHS[operation],
        {
            "type": "execution.command",
            "action": action,
            "command_id": command_id or f"cli-{operation}-{uuid.uuid4().hex}",
            "execution_id": execution_id,
            "expected_version": expected_version,
            "payload": payload or {},
        },
    )
    record = payload.get("execution") if isinstance(payload, dict) else None
    command = payload.get("command") if isinstance(payload, dict) else None
    if status == 404 or (isinstance(command, dict) and command.get("rejection_code") == "not_found"):
        print(tr(f"execution {execution_id}: not found", f"没有执行 {execution_id}"))
        return 1
    if isinstance(command, dict) and command.get("status") == "rejected":
        latest = command.get("latest_snapshot")
        version = latest.get("status_version") if isinstance(latest, dict) else None
        print(tr(f"execution {execution_id}: rejected ({command.get('rejection_code')}); latest_version={version}",
                 f"执行 {execution_id}：请求被拒绝（{command.get('rejection_code')}）；最新版本 {version}"))
        return 1
    if not isinstance(record, dict):
        detail = payload.get("error") if isinstance(payload, dict) else payload
        print(tr(f"execution {execution_id}: {detail or f'worker returned {status}'}",
                 f"执行 {execution_id}：{worker_client.problem(payload, f'Worker 返回了 {status}')}"))
        return 1
    print(f"status={record.get('status')} reason_code={record.get('reason_code')}")
    return 0 if status < 400 else 1


def _cmd_execution_wait(
    operation: str, execution_id: str, *, expected_version: int,
    command_id: str | None, wait_id: str, generation: int,
    value: str | None = None,
) -> int:
    if operation == "wait_answer":
        try:
            payload = {"wait_id": wait_id, "generation": generation, "answer": json.loads(value or "null")}
        except json.JSONDecodeError:
            print(tr("answer must be valid JSON", "answer 必须是有效的 JSON"), file=sys.stderr)
            return 2
    else:
        payload = {"wait_id": wait_id, "generation": generation}
        if value is not None:
            payload["reason"] = value
    return _cmd_execution_control(
        operation, execution_id, expected_version=expected_version,
        command_id=command_id, payload=payload,
    )


def _cmd_execution_trajectory(
    execution_id: str,
    *,
    fmt: str = "json",
    include_audit: bool = False,
) -> int:
    import urllib.parse

    encoded = urllib.parse.quote(execution_id, safe="")
    enc_fmt = urllib.parse.quote(fmt, safe="")
    inc = "true" if include_audit else "false"
    status, payload = _worker_request(
        "GET",
        f"/api/execution/{encoded}/trajectory?format={enc_fmt}&include_audit={inc}",
    )
    if status >= 400:
        print(json.dumps(payload, indent=2, default=str), file=sys.stderr)
        return 1
    if isinstance(payload, str):
        print(payload)
    else:
        print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return 0


def _cmd_execution_counterfactual(
    execution_id: str,
    *,
    fork_at_step: int = 0,
    override_model: str | None = None,
    override_prompt: str | None = None,
    override_tool_results_json: str = "{}",
) -> int:
    import urllib.parse

    try:
        override_tool_results = json.loads(override_tool_results_json or "{}")
    except json.JSONDecodeError:
        print(tr("override-tool-results must be valid JSON", "override-tool-results 必须是有效的 JSON"), file=sys.stderr)
        return 2
    encoded = urllib.parse.quote(execution_id, safe="")
    status, payload = _worker_request(
        "POST",
        f"/api/execution/{encoded}/counterfactual",
        {
            "fork_at_step": int(fork_at_step),
            "override_model": override_model,
            "override_prompt": override_prompt,
            "override_tool_results": override_tool_results,
        },
    )
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return 0 if status < 400 else 1


def _cmd_execution_signal(
    execution_id: str,
    *,
    signal_key: str,
    payload_json: str = "null",
) -> int:
    import urllib.parse

    try:
        sig_payload = json.loads(payload_json or "null")
    except json.JSONDecodeError:
        print(tr("payload must be valid JSON", "payload 必须是有效的 JSON"), file=sys.stderr)
        return 2
    encoded = urllib.parse.quote(execution_id, safe="")
    status, payload = _worker_request(
        "POST",
        f"/api/execution/{encoded}/signal",
        {"signal_key": signal_key, "payload": sig_payload},
    )
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return 0 if status < 400 else 1


def _cmd_evals_list(*, limit: int = 100) -> int:
    status, payload = _worker_request("GET", f"/api/evals/suites?limit={max(1, int(limit))}")
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return 0 if status < 400 else 1


def _cmd_evals_run(suite_id: str, *, version: int | None = None) -> int:
    body: dict[str, Any] = {"suite_id": suite_id}
    if version is not None:
        body["version"] = int(version)
    status, payload = _worker_request("POST", "/api/evals/run", body)
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return 0 if status < 400 else 1


def _cmd_evals_diff(baseline_id: str, candidate_id: str) -> int:
    import urllib.parse

    b = urllib.parse.quote(baseline_id, safe="")
    c = urllib.parse.quote(candidate_id, safe="")
    status, payload = _worker_request("GET", f"/api/evals/runs/{b}/diff/{c}")
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return 0 if status < 400 else 1


def _cmd_evals_matrix(suite_id: str, *, variants_json: str, version: int | None = None) -> int:
    import urllib.parse

    try:
        variants = json.loads(variants_json)
    except json.JSONDecodeError:
        print(tr("variants must be valid JSON", "variants 必须是有效的 JSON"), file=sys.stderr)
        return 2
    if not isinstance(variants, list):
        print(tr("variants must be a JSON array", "variants 必须是 JSON 数组"), file=sys.stderr)
        return 2
    encoded = urllib.parse.quote(suite_id, safe="")
    body: dict[str, Any] = {"variants": variants}
    if version is not None:
        body["version"] = int(version)
    status, payload = _worker_request("POST", f"/api/evals/suites/{encoded}/matrix", body)
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return 0 if status < 400 else 1


def _cmd_execution_fork_live(
    execution_id: str,
    *,
    fork_at_step: int = 0,
    override_model: str | None = None,
    override_prompt: str | None = None,
    override_tool_results_json: str = "{}",
) -> int:
    import urllib.parse

    try:
        override_tool_results = json.loads(override_tool_results_json or "{}")
    except json.JSONDecodeError:
        print(tr("override_tool_results must be valid JSON", "override_tool_results 必须是有效的 JSON"), file=sys.stderr)
        return 2
    if not isinstance(override_tool_results, dict):
        print(tr("override_tool_results must decode to a JSON object", "override_tool_results 必须是 JSON 对象"), file=sys.stderr)
        return 2
    encoded = urllib.parse.quote(execution_id, safe="")
    status, payload = _worker_request(
        "POST",
        f"/api/executions/{encoded}/fork-live",
        {
            "fork_at_step": int(fork_at_step),
            "override_model": override_model,
            "override_prompt": override_prompt,
            "override_tool_results": override_tool_results,
        },
    )
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return 0 if status < 400 else 1


def _cmd_execution_cache_health(*, workspace_id: str | None = None, since: float | None = None) -> int:
    import urllib.parse

    params: dict[str, str] = {}
    if workspace_id:
        params["workspace_id"] = workspace_id
    if since is not None:
        params["since"] = str(float(since))
    qs = f"?{urllib.parse.urlencode(params)}" if params else ""
    status, payload = _worker_request("GET", f"/api/usage/cache-health{qs}")
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return 0 if status < 400 else 1


def _cmd_execution_invoices(
    *,
    workspace_id: str | None = None,
    period_start: float | None = None,
    period_end: float | None = None,
) -> int:
    import urllib.parse

    params: dict[str, str] = {}
    if workspace_id:
        params["workspace_id"] = workspace_id
    if period_start is not None:
        params["period_start"] = str(float(period_start))
    if period_end is not None:
        params["period_end"] = str(float(period_end))
    qs = f"?{urllib.parse.urlencode(params)}" if params else ""
    status, payload = _worker_request("GET", f"/api/usage/invoices{qs}")
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return 0 if status < 400 else 1


def _cmd_execution_workspace_purge(
    workspace_id: str,
    *,
    delete_sessions: bool = True,
    anonymize_audit: bool = True,
    dry_run: bool = False,
) -> int:
    import urllib.parse

    encoded = urllib.parse.quote(workspace_id, safe="")
    status, payload = _worker_request(
        "POST",
        f"/api/workspaces/{encoded}/purge",
        {
            "delete_sessions": bool(delete_sessions),
            "anonymize_audit": bool(anonymize_audit),
            "dry_run": bool(dry_run),
        },
    )
    print(json.dumps(payload, indent=2, ensure_ascii=False, default=str))
    return 0 if status < 400 else 1
