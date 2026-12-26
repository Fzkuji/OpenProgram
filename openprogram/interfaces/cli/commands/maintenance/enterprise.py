"""CLI dispatch handlers for ``approvals``, ``analytics``, and ``compliance``."""
from __future__ import annotations

from openprogram.interfaces.cli.commands._output import emit_error, emit_json, format_table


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
            from openprogram.host._platform.language import tr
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
                print("No pending approval waits.")
                return 0
            print(
                format_table(
                    ["Wait ID", "Execution", "Prompt"],
                    [[it["wait_id"], it["execution_id"], it["prompt"][:60]] for it in items],
                )
            )
            return 0

        if verb == "decide":
            res = get_approval_escalation_router().resolve_durable_wait(
                args.wait_id,
                decision=args.decision,
                scope=args.scope,
                reason=getattr(args, "reason", "") or "",
            )
            if as_json:
                emit_json(res)
            else:
                print(f"Approval {res['wait_id']} -> {res['status']} ({res.get('outcome')})")
            return 0
    except Exception as exc:
        emit_error(str(exc), as_json=as_json)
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
                print("No recorded traces.")
                return 0
            print(
                format_table(
                    ["Trace ID", "Model", "Status", "Latency(ms)", "Cost($)"],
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
                print("No prompt versions registered.")
                return 0
            print(
                format_table(
                    ["Hash", "Name", "Version", "Workspace"],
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
                print(
                    f"{args.baseline} vs {args.candidate}: "
                    f"latency_delta={comp['deltas']['latency_ms_delta']}ms, "
                    f"cost_delta={comp['deltas']['cost_usd_delta']}"
                )
            return 0

        if verb == "models-health":
            models = get_adaptive_model_router().snapshot()
            if as_json:
                emit_json({"models": models})
                return 0
            if not models:
                print("No model router health samples recorded.")
                return 0
            print(
                format_table(
                    ["Provider", "Model", "Samples", "EWMA(ms)", "ErrRate", "Degraded"],
                    [
                        [
                            m["provider"],
                            m["model_id"],
                            str(m["samples"]),
                            str(m["ewma_latency_ms"]),
                            str(m["ewma_error_rate"]),
                            str(m["degraded"]),
                        ]
                        for m in models
                    ],
                )
            )
            return 0
    except Exception as exc:
        emit_error(str(exc), as_json=as_json)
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
                print(f"Compliance bundle generated ({sig['alg']}, sha256={sig['payload_sha256'][:16]}...)")
            return 0

        if verb == "retention-list":
            locks = get_audit_chain_store().list_retention_locks()
            if as_json:
                emit_json({"retention_locks": locks})
                return 0
            if not locks:
                print("No workspace retention locks active.")
                return 0
            print(
                format_table(
                    ["Workspace", "Retain Until", "Legal Hold", "Reason"],
                    [
                        [
                            lk["workspace_id"],
                            str(lk["retain_until"]),
                            str(lk["legal_hold"]),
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
                print(f"Retention lock set for {lock['workspace_id']} until {lock['retain_until']}")
            return 0
    except Exception as exc:
        emit_error(str(exc), as_json=as_json)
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
                print(f"Routing policy ({ws}): {'configured' if pol else 'none'}")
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
                print(f"Saved routing policy for {ws} v{pol.version}")
            return 0
        if verb == "shadow-summary":
            summ = store.shadow_summary(workspace_id=getattr(args, "workspace_id", None))
            if as_json:
                emit_json(summ)
            else:
                print(f"Shadow mirror total={summ['total']}, ok={summ['success_count']}")
            return 0
        if verb == "cache-stats":
            st = get_gateway_response_cache().stats(workspace_id=getattr(args, "workspace_id", None))
            if as_json:
                emit_json(st)
            else:
                print(f"Gateway cache enabled={st['enabled']} hit_rate={st['hit_rate']}")
            return 0
        if verb == "cache-invalidate":
            removed = get_gateway_response_cache().invalidate_workspace(ws)
            payload = {"ok": True, "workspace_id": ws, "removed": removed}
            if as_json:
                emit_json(payload)
            else:
                print(f"Invalidated {removed} cache entries for {ws}")
            return 0
    except Exception as exc:
        emit_error(str(exc), as_json=as_json)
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
                print("No ABAC policies registered.")
            else:
                print(format_table(["Policy ID", "Workspace", "Name", "Effect"], [[r["policy_id"], r["workspace_id"], r["name"], r["effect"]] for r in rows]))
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
                print(f"Effect={sim['effect']} rule={sim.get('matched_rule_name')}")
            return 0
        if verb == "delete":
            deleted = eng.delete_policy(str(args.policy_id))
            if as_json:
                emit_json({"deleted": deleted, "policy_id": args.policy_id})
            else:
                print(f"Policy {args.policy_id} deleted={deleted}")
            return 0
    except Exception as exc:
        emit_error(str(exc), as_json=as_json)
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
                print("No tenant quotas configured.")
            else:
                print(format_table(["Tenant", "RPM", "Burst", "TPM", "SpendCap($)"], [[r["tenant_id"], str(r["rpm"]), str(r["burst"]), str(r["tpm"]), str(r["spend_cap_usd"])] for r in rows]))
            return 0
        if verb == "get":
            rec = store.get_quota(args.tenant_id)
            payload = {"tenant_id": args.tenant_id, "quota": rec.to_dict() if rec is not None else None}
            if as_json:
                emit_json(payload)
            else:
                print(f"Quota {args.tenant_id}: {'present' if rec else 'none'}")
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
                print(f"Updated quota for {rec.tenant_id}: rpm={rec.rpm} burst={rec.burst}")
            return 0
        if verb == "delete":
            deleted = store.delete_quota(args.tenant_id)
            if as_json:
                emit_json({"ok": deleted, "tenant_id": args.tenant_id, "deleted": deleted})
            else:
                print(f"Deleted quota for {args.tenant_id}: {deleted}")
            return 0
    except Exception as exc:
        emit_error(str(exc), as_json=as_json)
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
