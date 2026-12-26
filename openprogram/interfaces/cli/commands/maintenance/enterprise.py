"""CLI dispatch handlers for ``approvals``, ``analytics``, and ``compliance``."""
from __future__ import annotations

from urllib.parse import quote

from openprogram.host._platform.language import said, tr
from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table

#: How an approval stands and what was decided, in Chinese.
_WAITS = {"open": "等待中", "claimed": "处理中", "resolved": "已处理", "declined": "已拒绝", "expired": "已过期", "cancelled": "已取消",
          "approve": "批准", "deny": "拒绝", "timeout": "超时", "pending_quorum": "等待其他审批人"}


def _yes(value: object) -> str:
    return tr(str(value), "是" if value else "否")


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
        from openprogram.runtime.permissions.approvals.escalation import (
            get_approval_escalation_router,
        )

        if verb == "pending":
            from openprogram.runtime.permissions.approvals.card_text import heading

            waits = DurableWaitStore(default_store()).list_open(
                session_id=getattr(args, "session_id", None)
            )
            router = get_approval_escalation_router()
            items = [
                {
                    "wait_id": w.wait_id,
                    "execution_id": w.execution_id,
                    "kind": w.kind,
                    "prompt": tr(*heading(w.request)),
                    "escalation": router.get_escalation(w.wait_id),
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
                res = get_approval_escalation_router().resolve_durable_wait(args.wait_id, **answer)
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


def dispatch_analytics(args, parser) -> int:
    verb = getattr(args, "analytics_verb", None)
    if not verb:
        parser.print_commands()
        return 2
    as_json = bool(getattr(args, "json", False))
    try:
        from openprogram.models.providers.streaming.routing import get_adaptive_model_router
        from openprogram.operations.telemetry.trace_store import get_trace_analytics_store

        store = get_trace_analytics_store()
        if verb == "traces":
            data = store.query_traces(
                workspace_id=getattr(args, "workspace_id", None),
                model=getattr(args, "model", None),
                prompt_version=getattr(args, "prompt_version", None),
                limit=getattr(args, "limit", 50),
            )
            if as_json:
                emit_json(data)
                return 0
            rows = data["traces"]
            if not rows:
                print(tr("No recorded traces.", "没有追踪记录。"))
                return 0
            print(
                format_table(
                    [tr("Trace ID", "追踪 ID"), tr("Model", "模型"), tr("Status", "状态"), tr("Latency(ms)", "延迟(ms)"),
                     tr("Cost($)", "费用($)")],
                    [
                        [
                            r["trace_id"],
                            str(r["model"] or "-"),
                            r["status"],
                            str(r["latency_ms"] or 0),
                            f"{r['cost_usd']:.4f}",
                        ]
                        for r in rows
                    ],
                )
            )
            return 0

        if verb == "prompts":
            prompts = store.list_prompts(workspace_id=getattr(args, "workspace_id", None))
            if as_json:
                emit_json({"prompts": prompts})
                return 0
            if not prompts:
                print(tr("No prompt versions registered.", "没有登记的提示词版本。"))
                return 0
            print(
                format_table(
                    [tr("Hash", "哈希"), tr("Name", "名称"), tr("Version", "版本"), tr("Workspace", "工作区")],
                    [
                        [p["prompt_hash"], p["name"], p["version"], p["workspace_id"]]
                        for p in prompts
                    ],
                )
            )
            return 0

        if verb == "compare":
            comp = store.compare_prompts(
                args.baseline,
                args.candidate,
                workspace_id=getattr(args, "workspace_id", None),
            )
            if as_json:
                emit_json(comp)
            else:
                print(tr(
                    f"{args.baseline} vs {args.candidate}: "
                    f"latency_delta={comp['deltas']['latency_ms_delta']}ms, "
                    f"cost_delta={comp['deltas']['cost_usd_delta']}",
                    f"{args.candidate} 与 {args.baseline} 相比：延迟相差 {comp['deltas']['latency_ms_delta']}ms，"
                    f"费用相差 {comp['deltas']['cost_usd_delta']}",
                ))
            return 0

        if verb == "models-health":
            models = get_adaptive_model_router().snapshot()
            if as_json:
                emit_json({"models": models})
                return 0
            if not models:
                print(tr("No model router health samples recorded.", "没有模型路由器的健康采样记录。"))
                return 0
            print(
                format_table(
                    [tr("Provider", "服务商"), tr("Model", "模型"), tr("Samples", "采样数"), "EWMA(ms)", tr("ErrRate", "错误率"),
                     tr("Degraded", "已降级")],
                    [
                        [
                            m["provider"],
                            m["model_id"],
                            str(m["samples"]),
                            str(m["ewma_latency_ms"]),
                            str(m["ewma_error_rate"]),
                            _yes(m["degraded"]),
                        ]
                        for m in models
                    ],
                )
            )
            return 0
    except Exception as exc:
        emit_error(said(exc), as_json=as_json)
        return 1
    parser.print_commands()
    return 2


def dispatch_compliance(args, parser) -> int:
    verb = getattr(args, "compliance_verb", None)
    if not verb:
        parser.print_commands()
        return 2
    as_json = bool(getattr(args, "json", False))
    try:
        from openprogram.operations.compliance import ComplianceEvidenceBuilder
        from openprogram.state.audit_chain import get_audit_chain_store

        if verb == "evidence":
            bundle = ComplianceEvidenceBuilder().build_bundle(
                framework=getattr(args, "framework", "all"),
                workspace_id=getattr(args, "workspace_id", None),
            )
            if as_json:
                emit_json(bundle)
            else:
                sig = bundle["signature"]
                print(tr(f"Compliance bundle generated ({sig['alg']}, sha256={sig['payload_sha256'][:16]}...)",
                         f"已生成合规证据包（{sig['alg']}，sha256={sig['payload_sha256'][:16]}...）"))
            return 0

        if verb == "retention-list":
            locks = get_audit_chain_store().list_retention_locks()
            if as_json:
                emit_json({"retention_locks": locks})
                return 0
            if not locks:
                print(tr("No workspace retention locks active.", "没有生效的工作区保留锁。"))
                return 0
            print(
                format_table(
                    [tr("Workspace", "工作区"), tr("Retain Until", "保留至"), tr("Legal Hold", "法律保留"), tr("Reason", "原因")],
                    [
                        [
                            lk["workspace_id"],
                            str(lk["retain_until"]),
                            _yes(lk["legal_hold"]),
                            lk["reason"],
                        ]
                        for lk in locks
                    ],
                )
            )
            return 0

        if verb == "retention-set":
            lock = get_audit_chain_store().set_retention_lock(
                args.workspace_id,
                retain_until=float(args.retain_until),
                legal_hold=bool(getattr(args, "legal_hold", False)),
                reason=str(getattr(args, "reason", "") or ""),
            )
            if as_json:
                emit_json({"retention_lock": lock})
            else:
                print(tr(f"Retention lock set for {lock['workspace_id']} until {lock['retain_until']}",
                         f"已为 {lock['workspace_id']} 设置保留锁，保留至 {lock['retain_until']}"))
            return 0
    except Exception as exc:
        emit_error(said(exc), as_json=as_json)
        return 1
    parser.print_commands()
    return 2


def dispatch_routing(args, parser) -> int:
    verb = getattr(args, "routing_verb", None)
    if not verb:
        parser.print_commands()
        return 2
    as_json = bool(getattr(args, "json", False))
    try:
        from openprogram.models.providers.streaming.response_cache import get_gateway_response_cache
        from openprogram.models.providers.streaming.routing_policy import get_gateway_routing_policy_store

        ws = getattr(args, "workspace_id", "default") or "default"
        store = get_gateway_routing_policy_store()
        if verb == "policy-get":
            pol = store.get_policy(ws)
            payload = {"workspace_id": ws, "policy": pol.to_dict() if pol is not None else None}
            if as_json:
                emit_json(payload)
            else:
                print(tr(f"Routing policy ({ws}): {'configured' if pol else 'none'}",
                         f"路由策略（{ws}）：{'已设置' if pol else '未设置'}"))
            return 0
        if verb == "policy-set":
            import json as _json

            existing = store.get_policy(ws)
            raw_dg = getattr(args, "downgrade_json", None)
            downgrade = (
                _json.loads(raw_dg)
                if raw_dg is not None
                else (dict(existing.downgrade_model_map) if existing is not None else {})
            )
            raw_sbr = getattr(args, "soft_budget_ratio", None)
            sbr = (
                float(raw_sbr)
                if raw_sbr is not None
                else (float(existing.soft_budget_ratio) if existing is not None else 0.80)
            )
            pol = store.upsert_policy(
                ws,
                fallback_chains=dict(existing.fallback_chains) if existing is not None else None,
                hedged_models=dict(existing.hedged_models) if existing is not None else None,
                shadow_mirrors=dict(existing.shadow_mirrors) if existing is not None else None,
                soft_budget_ratio=sbr,
                downgrade_model_map=downgrade,
            )
            payload = {"ok": True, "policy": pol.to_dict()}
            if as_json:
                emit_json(payload)
            else:
                print(tr(f"Saved routing policy for {ws} v{pol.version}", f"已保存 {ws} 的路由策略 v{pol.version}"))
            return 0
        if verb == "shadow-summary":
            summ = store.shadow_summary(workspace_id=getattr(args, "workspace_id", None))
            if as_json:
                emit_json(summ)
            else:
                print(tr(f"Shadow mirror total={summ['total']}, ok={summ['success_count']}",
                         f"影子镜像：共 {summ['total']} 次，成功 {summ['success_count']} 次"))
            return 0
        if verb == "cache-stats":
            st = get_gateway_response_cache().stats(workspace_id=getattr(args, "workspace_id", None))
            if as_json:
                emit_json(st)
            else:
                print(tr(f"Gateway cache enabled={st['enabled']} hit_rate={st['hit_rate']}",
                         f"网关缓存：{'已启用' if st['enabled'] else '未启用'}，命中率 {st['hit_rate']}"))
            return 0
        if verb == "cache-invalidate":
            removed = get_gateway_response_cache().invalidate_workspace(ws)
            payload = {"ok": True, "workspace_id": ws, "removed": removed}
            if as_json:
                emit_json(payload)
            else:
                print(tr(f"Invalidated {removed} cache entries for {ws}", f"已清除 {ws} 的 {removed} 条缓存"))
            return 0
    except Exception as exc:
        emit_error(said(exc), as_json=as_json)
        return 1
    parser.print_commands()
    return 2


def dispatch_policies(args, parser) -> int:
    verb = getattr(args, "policies_verb", None)
    if not verb:
        parser.print_commands()
        return 2
    as_json = bool(getattr(args, "json", False))
    try:
        from openprogram.state.abac_policy import get_abac_policy_engine

        eng = get_abac_policy_engine()
        if verb == "list":
            rows = eng.list_policies(workspace_id=getattr(args, "workspace_id", None))
            if as_json:
                emit_json({"policies": rows})
            elif not rows:
                print(tr("No ABAC policies registered.", "没有登记的 ABAC 策略。"))
            else:
                print(format_table([tr("Policy ID", "策略 ID"), tr("Workspace", "工作区"), tr("Name", "名称"), tr("Effect", "效果")],
                                   [[r["policy_id"], r["workspace_id"], r["name"], r["effect"]] for r in rows]))
            return 0
        if verb == "simulate":
            ws = getattr(args, "workspace_id", "default") or "default"
            sim = eng.simulate(
                actor={"workspace_id": ws, "role": getattr(args, "role", "member")},
                action=str(args.action),
                workspace_id=ws,
            )
            if as_json:
                emit_json(sim)
            else:
                print(tr(f"Effect={sim['effect']} rule={sim.get('matched_rule_name')}",
                         f"效果：{sim['effect']}，匹配的规则：{sim.get('matched_rule_name') or '无'}"))
            return 0
        if verb == "delete":
            deleted = eng.delete_policy(str(args.policy_id))
            if as_json:
                emit_json({"deleted": deleted, "policy_id": args.policy_id})
            else:
                print(tr(f"Policy {args.policy_id} deleted={deleted}",
                         f"已删除策略 {args.policy_id}" if deleted else f"没有策略 {args.policy_id}，未删除"))
            return 0
    except Exception as exc:
        emit_error(said(exc), as_json=as_json)
        return 1
    parser.print_commands()
    return 2


def dispatch_quotas(args, parser) -> int:
    verb = getattr(args, "quotas_verb", None)
    if not verb:
        parser.print_commands()
        return 2
    as_json = bool(getattr(args, "json", False))
    try:
        from openprogram.state.tenant_quotas import get_tenant_quota_store

        store = get_tenant_quota_store()
        if verb == "list":
            rows = store.list_quotas(org_id=getattr(args, "org_id", None))
            if as_json:
                emit_json({"quotas": rows})
            elif not rows:
                print(tr("No tenant quotas configured.", "没有设置租户配额。"))
            else:
                print(format_table([tr("Tenant", "租户"), "RPM", tr("Burst", "突发"), "TPM", tr("SpendCap($)", "花费上限($)")], [
                    [r["tenant_id"], str(r["rpm"]), str(r["burst"]), str(r["tpm"]),
                     tr("None", "无") if r["spend_cap_usd"] is None else str(r["spend_cap_usd"])] for r in rows]))
            return 0
        if verb == "get":
            rec = store.get_quota(args.tenant_id)
            payload = {"tenant_id": args.tenant_id, "quota": rec.to_dict() if rec is not None else None}
            if as_json:
                emit_json(payload)
            else:
                print(tr(f"Quota {args.tenant_id}: {'present' if rec else 'none'}",
                         f"租户 {args.tenant_id} 的配额：{'已设置' if rec else '未设置'}"))
            return 0
        if verb == "set":
            rec = store.upsert_quota(
                args.tenant_id,
                rpm=int(getattr(args, "rpm", 120)),
                burst=int(getattr(args, "burst", 30)),
                max_concurrent=int(getattr(args, "max_concurrent", 16)),
                tpm=int(getattr(args, "tpm", 0)),
                spend_cap_usd=float(args.spend_cap_usd) if getattr(args, "spend_cap_usd", None) is not None else None,
                soft_budget_ratio=float(getattr(args, "soft_budget_ratio", 0.80)),
            )
            if as_json:
                emit_json({"ok": True, "quota": rec.to_dict()})
            else:
                print(tr(f"Updated quota for {rec.tenant_id}: rpm={rec.rpm} burst={rec.burst}",
                         f"已更新租户 {rec.tenant_id} 的配额：RPM {rec.rpm}，突发 {rec.burst}"))
            return 0
        if verb == "delete":
            deleted = store.delete_quota(args.tenant_id)
            if as_json:
                emit_json({"ok": deleted, "tenant_id": args.tenant_id, "deleted": deleted})
            else:
                print(tr(f"Deleted quota for {args.tenant_id}: {deleted}",
                         f"已删除租户 {args.tenant_id} 的配额" if deleted else f"租户 {args.tenant_id} 没有配额，未删除"))
            return 0
    except Exception as exc:
        emit_error(said(exc), as_json=as_json)
        return 1
    parser.print_commands()
    return 2


__all__ = [
    "dispatch_analytics",
    "dispatch_approvals",
    "dispatch_compliance",
    "dispatch_policies",
    "dispatch_quotas",
    "dispatch_routing",
]
