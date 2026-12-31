"""``openprogram approvals``: list the approvals that wait, and decide one."""
from __future__ import annotations

from urllib.parse import quote

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table

#: How an approval stands and what was decided, in Chinese.
_WAITS = {"open": "等待中", "claimed": "处理中", "resolved": "已处理", "declined": "已拒绝", "expired": "已过期", "cancelled": "已取消",
          "approve": "批准", "deny": "拒绝", "timeout": "超时"}


def _decided_by_worker(wait_id: str, answer: dict) -> dict | None:
    """The Worker takes the answer: it has the run that waits, and the clients that show the card. None without one."""
    from openprogram.host.security.backend_endpoint import OwnerAuthError, resolve_backend_endpoint
    from openprogram.interfaces.cli import worker_client

    try:
        endpoint = resolve_backend_endpoint()
    except OwnerAuthError as exc:
        from openprogram.host.worker.process import current_worker_pid

        # A challenge can time out or the token can change while the Worker holds the wait.
        if current_worker_pid() is not None:
            raise RuntimeError(tr("Could not authenticate the running Worker. Retry the approval.",
                                  "无法验证正在运行的 Worker，请重试审批。")) from exc
        return None
    status, result = worker_client.request(
        endpoint, "POST", f"/api/approvals/{quote(wait_id, safe='')}/decide", answer, exit_if_unreachable=False)
    if status == 0:
        raise RuntimeError(tr("OpenProgram did not answer. Look at `openprogram approvals pending` before you try again.",
                              "OpenProgram 没有响应。重试前请先查看 `openprogram approvals pending`。"))
    if status >= 400:
        raise RuntimeError(worker_client.problem(result, f"HTTP {status}"))
    return result


def dispatch_approvals(args, parser) -> int:
    verb = getattr(args, "approvals_verb", None)
    if not verb:
        parser.print_commands()
        return 2
    as_json = bool(getattr(args, "json", False))
    try:
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.waits import DurableWaitStore

        if verb == "pending":
            from openprogram.runtime.permissions.approvals.card_text import heading

            waits = DurableWaitStore(default_store()).list_open(
                session_id=getattr(args, "session_id", None)
            )
            items = [
                {
                    "wait_id": w.wait_id,
                    "execution_id": w.execution_id,
                    "kind": w.kind,
                    "prompt": tr(*heading(w.request)),
                }
                for w in waits
                if w.kind == "approval"
            ]
            if as_json:
                emit_json({"approvals": items})
                return 0
            if not items:
                print(tr("No pending approval waits.", "没有等待处理的审批。"))
                return 0
            print(
                format_table(
                    [tr("Wait ID", "等待 ID"), tr("Execution", "执行"), tr("Prompt", "内容")],
                    [[it["wait_id"], it["execution_id"], it["prompt"][:60]] for it in items],
                )
            )
            return 0

        if verb == "decide":
            answer = {"decision": args.decision, "scope": args.scope, "reason": getattr(args, "reason", "") or ""}
            res = _decided_by_worker(args.wait_id, answer)
            if res is None:         # the run goes on when a Worker starts
                from openprogram.runtime.permissions.approvals.decide import resolve_durable_wait

                res = resolve_durable_wait(args.wait_id, **answer)
            if as_json:
                emit_json(res)
            else:
                status, outcome = res["status"], res.get("outcome")
                print(tr(f"Approval {res['wait_id']} -> {status} ({outcome})",
                         f"审批 {res['wait_id']}：{_WAITS.get(status, status)}（{_WAITS.get(outcome, outcome) or '无结果'}）"))
            return 0
    except Exception as exc:
        emit_error(said(exc), as_json=as_json)
        return 1
    parser.print_commands()
    return 2


__all__ = ["dispatch_approvals"]
