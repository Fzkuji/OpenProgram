"""Pure, side-effect-free 12-layer permission decision inspector.

Mirrors the exact evaluation order of :mod:`openprogram.runtime.permissions.policy`
so operators can explain any tool call (via ``/permissions explain`` or
``GET``/``POST /api/permissions/explain``) as structured JSON or readable Markdown
without executing tools, mutating state, or emitting audit events.
"""
from __future__ import annotations

import logging
import os
from types import SimpleNamespace
from typing import Any

_log = logging.getLogger(__name__)

from openprogram.host._platform.language import tr
from openprogram.runtime.permissions import identity, policy, site_rules, tool_profiles
from openprogram.runtime.permissions.authority import owner_authority, owner_principal_id
from openprogram.runtime.permissions.auto_mode.classifier import (
    load_auto_mode_custom_rules,
    safe_call,
)
from openprogram.runtime.permissions.auto_mode.risk_tier import assess_tool_risk
from openprogram.runtime.permissions.modes import (
    PermissionRules,
    as_permission_rules,
    auto_review_by_model,
    global_default_permission,
    normalize_permission,
    resolve_mode,
)
from openprogram.runtime.permissions.session_facts import facts
from openprogram.state.worktree.context import current_worktree_path, reset_worktree, set_worktree

_FALLBACK_UNSAFE_IN_PLAN = frozenset({
    "bash",
    "exec",
    "shell",
    "write",
    "write_file",
    "edit",
    "edit_file",
    "multi_edit",
    "apply_patch",
    "delete",
    "execute_code",
    "ptc_execute",
    "write_stdin",
    "terminal_use",
    "computer_use",
    "worktree_create",
    "worktree_merge",
    "worktree_discard",
    "worktree_keep",
    "send_message",
    "chat_send",
    "send_file",
})


def _load_global_rules() -> PermissionRules:
    from openprogram.state.user.config import read_config

    cfg = read_config() or {}
    tools_cfg = cfg.get("tools") if isinstance(cfg, dict) else {}
    raw = tools_cfg.get("permission_rules") if isinstance(tools_cfg, dict) else None
    return as_permission_rules(raw) or PermissionRules()


def _resolve_rules(
    *,
    rules: PermissionRules | dict[str, Any] | None,
    session_id: str | None,
    req: Any,
) -> PermissionRules:
    if rules is not None:
        return as_permission_rules(rules) or PermissionRules()
    if req is not None and getattr(req, "permission_rules", None) is not None:
        return as_permission_rules(req.permission_rules) or PermissionRules()
    if session_id:
        try:
            from openprogram.runtime.permissions.rule import load_merged_rules

            return load_merged_rules(session_id)
        except Exception:
            _log.debug("failed loading merged permission rules for session %s", session_id, exc_info=True)
    return _load_global_rules()


def _resolve_effective_mode(
    *,
    permission_mode: str | None,
    session_id: str | None,
    req: Any,
) -> str:
    if permission_mode is not None and str(permission_mode).strip():
        normalized = normalize_permission(permission_mode)
        if normalized is None:
            raise ValueError(f"invalid permission_mode: {permission_mode!r}")
        return normalized
    if req is not None and getattr(req, "permission_mode", None):
        return normalize_permission(req.permission_mode) or global_default_permission()
    if session_id:
        try:
            proj_defaults = facts().project_defaults(session_id) or {}
            return resolve_mode(None, proj_defaults.get("permission_mode"))
        except Exception:
            _log.debug("failed reading project defaults for session %s", session_id, exc_info=True)
    return global_default_permission()


def _resolve_cwd(*, cwd: str | None, session_id: str | None) -> str:
    if isinstance(cwd, str) and cwd.strip():
        return os.path.expanduser(cwd.strip())
    if session_id:
        try:
            from openprogram.host import runtime_facts

            sess_dir = runtime_facts.session_workdir(session_id)
            if isinstance(sess_dir, str) and sess_dir.strip():
                return sess_dir.strip()
        except Exception:
            _log.debug("failed reading session workdir for %s", session_id, exc_info=True)
    wt = current_worktree_path()
    if wt:
        return wt
    try:
        from openprogram.state.paths import configured_workdir

        cfg_wd = configured_workdir()
        if cfg_wd:
            return str(cfg_wd)
    except Exception:
        _log.debug("failed reading configured_workdir", exc_info=True)
    return os.getcwd()


def _resolve_agent_tool(tool_name: str, agent_tool: Any) -> Any:
    if agent_tool is not None:
        return agent_tool
    from openprogram.runtime import program_host

    if program_host.loaded():
        host = program_host.host()
        found = host.get_agent_tool(tool_name) or host.get(tool_name)
        if found is not None:
            return found
    for candidate in tool_profiles.dispatch_tools() or ():
        if getattr(candidate, "name", None) == tool_name:
            return candidate
    return SimpleNamespace(
        name=tool_name,
        _accept_edits_safe=(tool_name in {"edit", "edit_file", "write", "write_file", "apply_patch"}),
    )


def _unsafe_in_plan(tool_name: str, args: dict[str, Any]) -> bool:
    from openprogram.runtime import program_host
    from openprogram.runtime.permissions.file_safety import written_targets

    if program_host.loaded():
        try:
            if "plan" in program_host.host().unsafe_in_for(tool_name):
                return True
        except Exception:
            _log.debug("unsafe_in_for lookup failed for %s", tool_name, exc_info=True)
    try:
        if written_targets(tool_name, args):
            return True
    except Exception:
        _log.debug("written_targets inspection failed for %s", tool_name, exc_info=True)
    found = tool_profiles.profile(tool_name)
    if found is not None and found.capability is not None:
        try:
            if found.capability(args) == "fs.write":
                return True
        except Exception:
            _log.debug("profile capability inspection failed for %s", tool_name, exc_info=True)
    if tool_name in _FALLBACK_UNSAFE_IN_PLAN:
        return True
    if safe_call(tool_name, args):
        return False
    return False


def _build_synthetic_request(
    *,
    session_id: str | None,
    permission_mode: str,
    rules: PermissionRules,
    req: Any,
    authority: dict[str, Any] | None = None,
) -> Any:
    if req is not None:
        data = dict(getattr(req, "__dict__", {}))
        data["permission_mode"] = permission_mode
        data["permission_rules"] = rules
        return SimpleNamespace(**data)
    auth = dict(authority) if isinstance(authority, dict) and authority else owner_authority(owner_principal_id())
    auth.setdefault("speaker_kind", "owner")
    auth.setdefault("authority_tier", "owner")
    auth.setdefault("interaction", "interactive")
    fields: dict[str, Any] = {
        "session_id": str(session_id or ""),
        "source": "inspector",
        "permission_mode": permission_mode,
        "permission_rules": rules,
        "user_text": "",
        "additional_working_dirs": [],
        "agent_id": "main",
        "workspace_id": str(auth.get("workspace_id") or "default"),
        "org_id": auth.get("org_id"),
        "project_id": auth.get("project_id"),
        "authority": dict(auth),
    }
    for key, val in auth.items():
        if key not in fields:
            fields[key] = val
    return SimpleNamespace(**fields)


def _sandbox_summary(tool_name: str, args: dict[str, Any], req: Any) -> dict[str, Any]:
    from openprogram.state.sandbox import settings as sandbox_settings

    mode = sandbox_settings.MODE_OFF
    writable_roots: list[str] = []
    deny_read: list[str] = []
    deny_write: list[str] = []
    try:
        from openprogram.state.settings import setting_value

        mode = str(setting_value("sandbox.mode") or sandbox_settings.MODE_OFF)
        writable_roots = list(setting_value("sandbox.writable_roots") or [])
        deny_read = list(setting_value("sandbox.deny_read") or [])
        deny_write = list(setting_value("sandbox.deny_write") or [])
    except Exception:
        _log.debug("sandbox settings read failed during permission explain", exc_info=True)
    backend = "none"
    try:
        from openprogram.host import sandbox as host_sandbox

        detect = getattr(host_sandbox, "detect_backend", None)
        if callable(detect):
            backend = str(detect() or "none")
    except Exception:
        backend = "unknown"
    try:
        path_safe = bool(identity.path_is_safe(tool_name, args, req))
    except Exception:
        path_safe = False
    shell_or_code = tool_name.lower() in {"bash", "exec", "shell", "execute_code", "ptc_execute"}
    enforced = shell_or_code and mode not in {sandbox_settings.MODE_OFF, sandbox_settings.MODE_DANGER_FULL_ACCESS}
    return {
        "mode": mode,
        "backend": backend,
        "enforced_for_tool": enforced,
        "path_safe": path_safe,
        "writable_roots_count": len(writable_roots),
        "deny_read_count": len(deny_read),
        "deny_write_count": len(deny_write),
    }


def _layer_row(
    index: str,
    layer_id: str,
    name: str,
    status: str,
    *,
    outcome: str | None = None,
    code: str | None = None,
    matched_rule: str | None = None,
    detail: str = "",
) -> dict[str, Any]:
    return {
        "index": index,
        "id": layer_id,
        "name": name,
        "status": status,
        "outcome": outcome,
        "code": code,
        "matched_rule": matched_rule,
        "detail": detail,
    }


def explain_permission_decision(
    tool_name: str,
    args: dict[str, Any] | None = None,
    *,
    session_id: str | None = None,
    permission_mode: str | None = None,
    cwd: str | None = None,
    rules: PermissionRules | dict[str, Any] | None = None,
    agent_tool: Any = None,
    req: Any = None,
    authority: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Explain how all 12 layers of :mod:`policy` decide ``(tool_name, args)``.

    Pure and side-effect-free: never runs tools, mutates stores, or emits audit
    events. Returns structured JSON plus a pre-rendered ``markdown`` field.
    """
    clean_tool = str(tool_name or "").strip()
    if not clean_tool:
        raise ValueError("tool_name is required")
    if args is not None and not isinstance(args, dict):
        raise ValueError("args must be a JSON object")
    tool_args = dict(args or {})

    eff_mode = _resolve_effective_mode(permission_mode=permission_mode, session_id=session_id, req=req)
    eff_rules = _resolve_rules(rules=rules, session_id=session_id, req=req)
    eff_cwd = _resolve_cwd(cwd=cwd, session_id=session_id)
    eff_tool = _resolve_agent_tool(clean_tool, agent_tool)
    eff_req = _build_synthetic_request(
        session_id=session_id,
        permission_mode=eff_mode,
        rules=eff_rules,
        req=req,
        authority=authority,
    )

    wt_token = set_worktree(eff_cwd)
    try:
        return _evaluate_all_layers(
            clean_tool,
            tool_args,
            eff_tool=eff_tool,
            eff_req=eff_req,
            eff_rules=eff_rules,
            eff_mode=eff_mode,
            eff_cwd=eff_cwd,
            session_id=session_id,
        )
    finally:
        reset_worktree(wt_token)


def _identity_decide_pure(eff_tool: Any, eff_req: Any, args: dict[str, Any]):
    """Side-effect-free mirror of :func:`identity.decide` (never emits audit events)."""
    from openprogram.runtime.permissions import file_safety, refusal
    from openprogram.runtime.permissions.refusal import Decision
    from openprogram.runtime.permissions.tool_authority import decide_tool_authority

    name = eff_tool.name
    authority = decide_tool_authority(eff_req, name, args)
    if not authority.allowed:
        room = (getattr(eff_req, "peer_kind", None) or "direct") != "direct"
        item = refusal.authority(name, args, authority, getattr(eff_req, "speaker_display", None), room=room)
        return Decision("deny", item.code, "identity", refusal=item, authority=authority)
    if name in identity.READ_PATH_TOOLS and identity.check_in(eff_req) and isinstance(args, dict):
        for raw in (args.get("path"), args.get("file_path")):
            reason = file_safety.check_in_read_refusal(raw, eff_req) if isinstance(raw, str) and raw.strip() else None
            if reason:
                item = refusal.check_in_read(name, args, reason)
                return Decision("deny", item.code, "identity", refusal=item)
    if identity.unattended(eff_req):
        action: str | None = None
        if name in identity.SCHEDULED_MEMORY_TOOLS and getattr(eff_req, "source", None) in {"cron", "scheduler"}:
            action = "run the Memory lifecycle"
        elif name in identity.WORKTREE_TOOLS or name in identity.RISKY_TOOLS:
            action = f"execute {name}"
        elif file_safety.names_written_files(name) and not file_safety.written_targets(name, args):
            action = f"call {name} without a target path that can be read"
        elif not identity.path_is_safe(name, args, eff_req):
            action = "write outside its working directories"
        if action:
            item = refusal.scope(name, args, getattr(eff_req, "source", ""), action)
            return Decision("deny", item.code, "identity", refusal=item)
    scripts = identity.page_script(name, args)
    if scripts and identity.unattended(eff_req):
        item = refusal.page_script_denial(name, args)
        return Decision("deny", item.code, "identity", refusal=item)
    if (scripts or identity.destructive_delete(name, args)) and identity.outside_text(eff_req) and not identity._owner_bypass_outside_text(eff_req):
        item = refusal.outside_text(name, args)
        return Decision("deny", item.code, "identity", refusal=item)
    return None


def _evaluate_all_layers(
    name: str,
    args: dict[str, Any],
    *,
    eff_tool: Any,
    eff_req: Any,
    eff_rules: PermissionRules,
    eff_mode: str,
    eff_cwd: str,
    session_id: str | None,
) -> dict[str, Any]:
    from openprogram.runtime.events.hook_protocol import active_hook_directive
    from openprogram.runtime.permissions.file_safety import read_only_reference_refusal
    from openprogram.runtime.permissions.rule import rule_origin
    from openprogram.runtime.security.dataflow_firewall import evaluate_dataflow_firewall
    from openprogram.runtime.security.taint import mcp_raw_tool_name, mcp_server_name, session_taint
    from openprogram.state.safeguards.taint_ledger import TaintSinkPolicy, resolve_taint_policy

    layers: list[dict[str, Any]] = []
    winner_decision = None
    winner_layer_id = ""
    decided = False

    def _finish_hit(index: str, lid: str, label: str, dec, detail: str) -> None:
        nonlocal winner_decision, winner_layer_id, decided
        winner_decision = dec
        winner_layer_id = lid
        decided = True
        layers.append(_layer_row(
            index,
            lid,
            label,
            "matched",
            outcome=dec.outcome,
            code=dec.code,
            matched_rule=dec.rule,
            detail=detail,
        ))

    # Layer 1: Identity & authority gate (side-effect-free mirror)
    id_denied = _identity_decide_pure(eff_tool, eff_req, args)
    if id_denied is not None:
        _finish_hit(
            "1", "identity", "Identity & Authority Gate", id_denied,
            id_denied.refusal.why if id_denied.refusal else id_denied.code,
        )
    else:
        layers.append(_layer_row("1", "identity", "Identity & Authority Gate", "passed", detail="authority and scope checks passed"))

    # Layer 2: Read-only reference directories
    if decided:
        layers.append(_layer_row("2", "read_only_reference", "Read-Only Reference Guard", "not_reached"))
    else:
        ro = read_only_reference_refusal(name, args, eff_req)
        if ro:
            from openprogram.runtime.permissions import refusal

            dec = policy._deny(refusal.read_only_reference(name, args, ro))
            _finish_hit("2", "read_only_reference", "Read-Only Reference Guard", dec, f"path targets read-only reference {ro}")
        else:
            layers.append(_layer_row("2", "read_only_reference", "Read-Only Reference Guard", "passed", detail="no read-only reference targeted"))

    # Pre-resolve org / workspace / project context
    req_sid = getattr(eff_req, "session_id", None) or None
    auth_ctx = getattr(eff_req, "authority", None)
    auth_map = auth_ctx if isinstance(auth_ctx, dict) else {}
    ws_id = str(auth_map.get("workspace_id") or getattr(eff_req, "workspace_id", None) or "default")
    org_id = auth_map.get("org_id") or getattr(eff_req, "org_id", None)

    # Layer 3: Org / Workspace / Project Policy Preset
    mode_override: str | None = None
    org_preset: str | None = None
    org_configured = False
    org_eff_policy = None
    if decided:
        layers.append(_layer_row("3", "org_policy", "Organization / Workspace Policy", "not_reached"))
    else:
        try:
            org_configured = policy._org_hierarchy_configured()
            req_proj_id = getattr(eff_req, "project_id", None) or auth_map.get("project_id")
            if org_configured and req_proj_id is None and req_sid:
                try:
                    from openprogram.runtime.execution.projections.public import project_id_for_session

                    cand_proj = project_id_for_session(str(req_sid))
                    if cand_proj and cand_proj != "default":
                        req_proj_id = cand_proj
                except Exception:
                    req_proj_id = None
            if org_configured:
                org_eff_policy = policy._resolve_effective_org_policy(
                    org_id if isinstance(org_id, str) else None,
                    ws_id,
                    str(req_proj_id) if isinstance(req_proj_id, str) and req_proj_id else None,
                )
        except Exception:
            if not org_configured and policy._is_local_owner(eff_req):
                org_eff_policy = None
            else:
                from openprogram.runtime.permissions import refusal

                dec = policy._deny(
                    refusal.rule_deny(name, args, "org_policy_error", "Organization policy evaluation unavailable"),
                    rule="org_policy_error",
                )
                _finish_hit("3", "org_policy", "Organization / Workspace Policy", dec, "organization policy evaluation failed (fail-closed)")
        if not decided:
            org_preset = getattr(org_eff_policy, "permission_preset", None) if org_eff_policy is not None else None
            if org_preset == "read_only" and (not safe_call(name, args) or _unsafe_in_plan(name, args)):
                from openprogram.runtime.permissions import refusal

                dec = policy._deny(
                    refusal.rule_deny(
                        name, args, "org_policy:read_only",
                        "Organization/workspace policy enforces read_only preset",
                    ),
                    rule="org_policy:read_only",
                )
                _finish_hit("3", "org_policy", "Organization / Workspace Policy", dec, "read_only preset blocks mutating call")
            elif org_preset == "workspace":
                if eff_mode in {"bypass", "auto"}:
                    mode_override = "ask"
                layers.append(_layer_row(
                    "3", "org_policy", "Organization / Workspace Policy", "passed",
                    detail=f"workspace preset active{'; downgraded mode to ask' if mode_override else ''}",
                ))
            elif not org_configured:
                layers.append(_layer_row("3", "org_policy", "Organization / Workspace Policy", "skipped", detail="no org hierarchy configured"))
            else:
                layers.append(_layer_row("3", "org_policy", "Organization / Workspace Policy", "passed", detail=f"preset={org_preset or 'none'}"))

    effective_mode = mode_override or eff_mode

    # Taint policy & firewall pre-evaluation (always read-only so summary is accurate)
    try:
        taint_policy = resolve_taint_policy(
            org_id=org_id if isinstance(org_id, str) else None,
            workspace_id=ws_id,
        )
    except Exception:
        taint_policy = TaintSinkPolicy()
    taint_summary = session_taint(req_sid) if taint_policy.enabled else policy._session_taint_if_active(req_sid)
    fw_decision = None
    if taint_policy.enabled:
        fw_decision = evaluate_dataflow_firewall(
            name,
            args,
            session_id=req_sid,
            agent_tool=eff_tool,
            permission_mode=effective_mode,
            workspace_id=ws_id,
            org_id=org_id if isinstance(org_id, str) else None,
            taint=taint_summary,
            policy=taint_policy,
        )

    # Layer 4: Declarative ABAC policies
    if decided:
        layers.append(_layer_row("4", "abac", "Declarative ABAC Policies", "not_reached"))
    else:
        abac_has_db = False
        try:
            abac_has_db = policy._abac_configured()
            if not abac_has_db:
                layers.append(_layer_row("4", "abac", "Declarative ABAC Policies", "skipped", detail="no ABAC policies configured"))
            else:
                from openprogram.state.abac_policy import get_abac_policy_engine
                from openprogram.state.authority import _sanitize_groups

                abac = get_abac_policy_engine()
                if not abac.has_active_policies():
                    layers.append(_layer_row("4", "abac", "Declarative ABAC Policies", "skipped", detail="no active ABAC policies"))
                else:
                    abac_actor = {
                        "principal_id": auth_map.get("principal_id") or getattr(eff_req, "principal_id", None),
                        "workspace_id": ws_id,
                        "org_id": org_id,
                        "role": auth_map.get("role") or auth_map.get("authority_tier") or "owner",
                        "groups": list(_sanitize_groups(auth_map.get("groups"))),
                        "source": getattr(eff_req, "source", None),
                    }
                    abac_res = {
                        "tool": name,
                        "args_keys": sorted(str(k) for k in args.keys()),
                        "args": dict(args),
                    }
                    abac_dec = abac.evaluate(
                        actor=abac_actor,
                        action="tool:execute",
                        resource=abac_res,
                        context={
                            "permission_mode": effective_mode,
                            "session_id": req_sid,
                            "remote_files": policy._files_are_remote(),
                            "taint": {
                                "tier": taint_summary.tier,
                                "tainted": taint_summary.tainted,
                                "suspicious": taint_summary.suspicious,
                                "secret_bearing": taint_summary.secret_bearing,
                                "sink": fw_decision.sink if fw_decision is not None else None,
                                "arg_matched": fw_decision.arg_matched if fw_decision is not None else False,
                            },
                        },
                        workspace_id=ws_id,
                        org_id=org_id if isinstance(org_id, str) else None,
                    )
                    if abac_dec.effect == "deny":
                        from openprogram.runtime.permissions import refusal

                        rule_lbl = abac_dec.matched_rule_name or abac_dec.matched_rule_id or "abac"
                        dec = policy._deny(
                            refusal.rule_deny(name, args, rule_lbl, abac_dec.reason or "ABAC policy"),
                            rule=abac_dec.matched_rule_id,
                        )
                        _finish_hit("4", "abac", "Declarative ABAC Policies", dec, abac_dec.reason or f"denied by ABAC rule {rule_lbl}")
                    elif abac_dec.effect == "require_approval":
                        rule_lbl = abac_dec.matched_rule_name or abac_dec.matched_rule_id
                        dec = policy._ask_or_nobody(eff_tool, eff_req, args, "ABAC_APPROVAL", "rule", rule_lbl)
                        _finish_hit("4", "abac", "Declarative ABAC Policies", dec, abac_dec.reason or f"ABAC rule {rule_lbl} requires approval")
                    else:
                        layers.append(_layer_row("4", "abac", "Declarative ABAC Policies", "passed", detail="no blocking ABAC rule matched"))
        except Exception:
            if not abac_has_db and policy._is_local_owner(eff_req):
                layers.append(_layer_row("4", "abac", "Declarative ABAC Policies", "skipped", detail="unconfigured for local owner"))
            else:
                from openprogram.runtime.permissions import refusal

                dec = policy._deny(
                    refusal.rule_deny(name, args, "abac_error", "ABAC policy evaluation unavailable"),
                    rule="abac_error",
                )
                _finish_hit("4", "abac", "Declarative ABAC Policies", dec, "ABAC evaluation error (fail-closed)")

    # Layer 5: Dataflow-Taint Firewall
    if decided:
        layers.append(_layer_row("5", "taint_firewall", "Dataflow-Taint Firewall", "not_reached"))
    elif not taint_policy.enabled or fw_decision is None:
        layers.append(_layer_row("5", "taint_firewall", "Dataflow-Taint Firewall", "skipped", detail="taint firewall disabled"))
    elif fw_decision.action == "deny":
        from openprogram.runtime.permissions import refusal

        dec = policy._deny(
            refusal.taint_firewall(
                name, args, fw_decision.reason,
                sink=fw_decision.sink or "unknown", tier=fw_decision.tier,
            ),
            rule=fw_decision.rule_id,
        )
        _finish_hit("5", "taint_firewall", "Dataflow-Taint Firewall", dec, fw_decision.reason)
    elif fw_decision.action == "ask" and effective_mode != "bypass" and not policy._reads_for_a_task(name, args, eff_req, fw_decision):
        dec = policy._ask_or_nobody(eff_tool, eff_req, args, "TAINT_FIREWALL_ASK", "rule", rule=fw_decision.rule_id)
        _finish_hit("5", "taint_firewall", "Dataflow-Taint Firewall", dec, fw_decision.reason)
    else:
        layers.append(_layer_row(
            "5", "taint_firewall", "Dataflow-Taint Firewall", "passed",
            detail=f"tier={taint_summary.tier}, firewall_action={fw_decision.action}",
        ))

    # Layer 6: MCP Supply-Chain Quarantine
    mcp_srv = mcp_server_name(name, eff_tool)
    if decided:
        layers.append(_layer_row("6", "mcp_supply_chain", "MCP Supply-Chain Quarantine", "not_reached"))
    elif not mcp_srv:
        layers.append(_layer_row("6", "mcp_supply_chain", "MCP Supply-Chain Quarantine", "skipped", detail="not an MCP tool"))
    else:
        from openprogram.state.safeguards.mcp_supply_chain import (
            get_mcp_supply_chain_store,
            has_mcp_supply_chain_store,
        )

        if not has_mcp_supply_chain_store():
            layers.append(_layer_row("6", "mcp_supply_chain", "MCP Supply-Chain Quarantine", "skipped", detail="MCP supply-chain store unconfigured"))
        else:
            pin_store = get_mcp_supply_chain_store()
            pin_mode = pin_store.get_policy(ws_id).mode
            if pin_mode in {"off", "audit_only"}:
                layers.append(_layer_row("6", "mcp_supply_chain", "MCP Supply-Chain Quarantine", "skipped", detail=f"supply-chain policy mode={pin_mode}"))
            else:
                raw_mcp_tool = mcp_raw_tool_name(name, eff_tool)
                ws_pin = pin_store.get_pin(str(mcp_srv), str(raw_mcp_tool), workspace_id=ws_id)
                if ws_pin is not None and ws_pin.status != "pinned":
                    from openprogram.runtime.permissions import refusal

                    dec = policy._deny(
                        refusal.rule_deny(
                            name, args, f"mcp_pin:{ws_pin.status}",
                            ws_pin.quarantine_reason or f"MCP tool is {ws_pin.status} in workspace {ws_id}",
                        ),
                        rule=f"mcp_pin:{ws_pin.status}",
                    )
                    _finish_hit("6", "mcp_supply_chain", "MCP Supply-Chain Quarantine", dec, ws_pin.quarantine_reason or f"pin status={ws_pin.status}")
                else:
                    layers.append(_layer_row("6", "mcp_supply_chain", "MCP Supply-Chain Quarantine", "passed", detail=f"server={mcp_srv}, status={ws_pin.status if ws_pin else 'untracked'}"))

    # Evaluate owner permission rules once (for both trace & rules_explanation)
    rules_explanation = policy.explain_rules(eff_rules, name, args)
    verdict, matched_rule = policy.rule_for_call(eff_rules, name, args, session_id=req_sid)

    # Layer 7: Owner Deny Rules
    if decided:
        layers.append(_layer_row("7", "deny_rules", "Owner Deny Rules", "not_reached"))
    elif verdict == "deny":
        from openprogram.runtime.permissions import refusal

        origin = rule_origin(eff_req.session_id, matched_rule, "deny")
        dec = policy._deny(refusal.rule_deny(name, args, matched_rule, origin), rule=matched_rule)
        _finish_hit("7", "deny_rules", "Owner Deny Rules", dec, f"matched deny rule {matched_rule!r} ({origin})")
    else:
        layers.append(_layer_row("7", "deny_rules", "Owner Deny Rules", "passed", detail="no deny rule matched"))

    # Layer 8: Plan Mode Read-Only Promise
    if decided:
        layers.append(_layer_row("8", "plan_mode", "Plan Mode Read-Only Guard", "not_reached"))
    elif eff_mode == "plan" and _unsafe_in_plan(name, args):
        from openprogram.runtime.permissions import refusal

        dec = policy._deny(refusal.plan(name, args))
        _finish_hit("8", "plan_mode", "Plan Mode Read-Only Guard", dec, "Plan mode denies mutating tool calls")
    else:
        layers.append(_layer_row(
            "8", "plan_mode", "Plan Mode Read-Only Guard",
            "passed" if eff_mode == "plan" else "skipped",
            detail="read-only tool allowed in plan mode" if eff_mode == "plan" else f"mode is {eff_mode}, not plan",
        ))

    # Layer 8.5: PreToolUse Hook "ask" Directive
    hook_dir = active_hook_directive(name)
    if decided:
        layers.append(_layer_row("8.5", "hook_ask", "PreToolUse Hook Ask Directive", "not_reached"))
    elif hook_dir is not None and hook_dir.decision == "ask":
        hook_rule = hook_dir.hook_name or "PreToolUse"
        dec = policy._ask_or_nobody(eff_tool, eff_req, args, "HOOK_ASK", "hook", hook_rule)
        _finish_hit("8.5", "hook_ask", "PreToolUse Hook Ask Directive", dec, hook_dir.reason or f"hook {hook_rule} requested approval")
    else:
        layers.append(_layer_row("8.5", "hook_ask", "PreToolUse Hook Ask Directive", "passed", detail="no active PreToolUse ask directive"))

    # Layer 9: Owner Ask Rules & Sensitive Site Guard
    if decided:
        layers.append(_layer_row("9", "ask_rules", "Owner Ask Rules & Sensitive Sites", "not_reached"))
    elif verdict == "ask":
        code = "SITE_ASK" if site_rules.asks_about_site(name, matched_rule) else "RULE_ASK"
        dec = policy._ask_or_nobody(eff_tool, eff_req, args, code, "rule", matched_rule)
        _finish_hit("9", "ask_rules", "Owner Ask Rules & Sensitive Sites", dec, f"matched ask rule {matched_rule!r}")
    elif site_rules.sensitive_question(name, args, eff_rules, req_sid):
        dec = policy._ask_or_nobody(eff_tool, eff_req, args, "SITE_ASK", "rule")
        _finish_hit("9", "ask_rules", "Owner Ask Rules & Sensitive Sites", dec, "sensitive sign-in or payment page requires approval")
    else:
        layers.append(_layer_row("9", "ask_rules", "Owner Ask Rules & Sensitive Sites", "passed", detail="no ask rule or sensitive site triggered"))

    # Layer 10: Agent Outbound Hold
    if decided:
        layers.append(_layer_row("10", "outbound_hold", "Agent Outbound Draft Hold", "not_reached"))
    elif policy._held_outbound(name, eff_req):
        dec = policy._ask_or_nobody(eff_tool, eff_req, args, "RULE_OUTBOUND_HOLD", "rule")
        _finish_hit("10", "outbound_hold", "Agent Outbound Draft Hold", dec, "outbound send-on-behalf action held as draft")
    else:
        layers.append(_layer_row("10", "outbound_hold", "Agent Outbound Draft Hold", "passed", detail="not held as outbound draft"))

    # Layer 11: Owner Allow Rules & Subordinate PreToolUse Hook Allow
    if decided:
        layers.append(_layer_row("11", "allow_rules", "Owner Allow Rules & Hook Allow", "not_reached"))
    else:
        hook_allowed = False
        eff_verdict, eff_rule = verdict, matched_rule
        if (
            eff_verdict is None
            and hook_dir is not None
            and hook_dir.decision == "allow"
            and effective_mode != "plan"
            and eff_mode != "plan"
            and name != "exit_plan_mode"
        ):
            eff_verdict, eff_rule, hook_allowed = "allow", (hook_dir.hook_name or "PreToolUse"), True
        if eff_verdict == "allow":
            if org_preset == "workspace" and not safe_call(name, args) and not identity.path_is_safe(name, args, eff_req):
                from openprogram.runtime.permissions import refusal

                dec = policy._deny(
                    refusal.rule_deny(
                        name, args, "org_policy:workspace",
                        "Organization/workspace policy forbids out-of-workspace mutation",
                    ),
                    rule="org_policy:workspace",
                )
                _finish_hit("11", "allow_rules", "Owner Allow Rules & Hook Allow", dec, "workspace preset forbids out-of-workspace mutation despite allow rule")
            else:
                dec = policy._allow("hook", "HOOK_ALLOW", eff_rule) if hook_allowed else policy._allow("rule", "RULE_ALLOW", eff_rule)
                _finish_hit(
                    "11", "allow_rules", "Owner Allow Rules & Hook Allow", dec,
                    f"allowed by hook {eff_rule!r}" if hook_allowed else f"matched allow rule {eff_rule!r}",
                )
        else:
            layers.append(_layer_row("11", "allow_rules", "Owner Allow Rules & Hook Allow", "passed", detail="no allow rule matched"))

    # Layer 12: Mode Decision
    if decided:
        layers.append(_layer_row("12", "mode", "Permission Mode Decision", "not_reached"))
    else:
        dec = policy._mode_decision(eff_tool, eff_req, args, mode_override=mode_override)
        _finish_hit(
            "12", "mode", "Permission Mode Decision", dec,
            f"mode={effective_mode} resolved to {dec.outcome} ({dec.code})",
        )

    assert winner_decision is not None
    risk = assess_tool_risk(name, args, agent_tool=eff_tool, req=eff_req, taint=taint_summary)
    custom_auto = load_auto_mode_custom_rules()
    sandbox_info = _sandbox_summary(name, args, eff_req)
    taint_info = {
        "enabled": bool(taint_policy.enabled),
        "tier": taint_summary.tier,
        "tainted": bool(taint_summary.tainted),
        "suspicious": bool(taint_summary.suspicious),
        "secret_bearing": bool(taint_summary.secret_bearing),
        "sources": list(taint_summary.sources[:6]),
        "firewall_action": fw_decision.action if fw_decision is not None else None,
        "firewall_rule_id": fw_decision.rule_id if fw_decision is not None else None,
        "firewall_sink": fw_decision.sink if fw_decision is not None else None,
    }
    auto_tier_info = {
        "risk_tier": risk.tier,
        "reasons": list(risk.reasons),
        "tainted": bool(risk.tainted),
        "escalation": risk.escalation,
        "fast_allow": bool(risk.fast_allow),
        "safe_call": bool(safe_call(name, args)),
        "review_mode": "model" if auto_review_by_model() else "rules",
        "custom_rules_configured": bool(
            custom_auto["environment"] or custom_auto["allow"] or custom_auto["soft_deny"]
        ),
        "custom_allow_count": len(custom_auto["allow"]),
        "custom_soft_deny_count": len(custom_auto["soft_deny"]),
        "has_environment_context": bool(custom_auto["environment"]),
    }
    refusal_info = (
        {
            "layer": winner_decision.refusal.layer,
            "code": winner_decision.refusal.code,
            "why": winner_decision.refusal.why,
            "change": winner_decision.refusal.change,
            "text": winner_decision.refusal.text,
        }
        if winner_decision.refusal is not None
        else None
    )

    report: dict[str, Any] = {
        "tool": name,
        "args": args,
        "session_id": session_id,
        "cwd": eff_cwd,
        "permission_mode": effective_mode,
        "requested_permission_mode": eff_mode,
        "decision": winner_decision.outcome,
        "code": winner_decision.code,
        "winning_layer": winner_layer_id,
        "policy_layer": winner_decision.layer,
        "matched_rule": winner_decision.rule,
        "refusal": refusal_info,
        "rules_explanation": rules_explanation,
        "layers": layers,
        "sandbox": sandbox_info,
        "taint": taint_info,
        "auto_tier": auto_tier_info,
    }
    report["markdown"] = format_permission_explanation(report, markdown=True)
    return report


def format_permission_explanation(report: dict[str, Any], *, markdown: bool = True) -> str:
    """Format an :func:`explain_permission_decision` report into concise Markdown or plain text."""
    decision = str(report.get("decision") or "unknown").upper()
    tool = str(report.get("tool") or "")
    mode = str(report.get("permission_mode") or "")
    winning = str(report.get("winning_layer") or "")
    code = str(report.get("code") or "")
    matched_rule = report.get("matched_rule")
    cwd = str(report.get("cwd") or "")

    heading = tr(f"Permission Explain: `{tool}`", f"权限判定解释：`{tool}`")
    lines = [f"### {heading}" if markdown else heading]
    lines.append(
        tr(
            f"- **Decision**: `{decision}` (`{code}` via layer `{winning}`, mode `{mode}`)",
            f"- **判定结果**：`{decision}`（原因码 `{code}`，命中层 `{winning}`，模式 `{mode}`）",
        )
    )
    if matched_rule:
        lines.append(tr(f"- **Matched Rule**: `{matched_rule}`", f"- **命中规则**：`{matched_rule}`"))
    if cwd:
        lines.append(tr(f"- **Working Directory**: `{cwd}`", f"- **工作目录**：`{cwd}`"))

    refusal_info = report.get("refusal")
    if isinstance(refusal_info, dict) and refusal_info.get("why"):
        lines.append(tr(f"- **Reason**: {refusal_info['why']}", f"- **拒绝原因**：{refusal_info['why']}"))

    lines.append("")
    lines.append(tr("#### 12-Layer Evaluation", "#### 12 层权限评估"))
    for row in report.get("layers") or ():
        idx = row.get("index", "")
        lid = row.get("id", "")
        status = str(row.get("status") or "").upper()
        detail = str(row.get("detail") or "")
        outcome = row.get("outcome")
        suffix = f" -> `{outcome}` ({row.get('code')})" if outcome else ""
        tail = f" — {detail}" if detail else ""
        lines.append(f"- L{idx} `{lid}` [{status}]{suffix}{tail}")

    rules_exp = report.get("rules_explanation") or {}
    rule_matches = rules_exp.get("matches") or []
    if rule_matches:
        lines.append("")
        lines.append(tr("#### Matching Permission Rules", "#### 匹配的权限规则"))
        for item in rule_matches:
            lines.append(f"- `{item.get('decision')}`: `{item.get('rule')}`")

    sbx = report.get("sandbox") or {}
    taint = report.get("taint") or {}
    auto_tier = report.get("auto_tier") or {}
    lines.append("")
    lines.append(tr("#### Security Context Summary", "#### 安全上下文摘要"))
    lines.append(
        tr(
            f"- **Sandbox**: mode=`{sbx.get('mode')}`, backend=`{sbx.get('backend')}`, "
            f"enforced=`{sbx.get('enforced_for_tool')}`, path_safe=`{sbx.get('path_safe')}`",
            f"- **沙箱**：模式=`{sbx.get('mode')}`，后端=`{sbx.get('backend')}`，"
            f"对该工具生效=`{sbx.get('enforced_for_tool')}`，路径安全=`{sbx.get('path_safe')}`",
        )
    )
    lines.append(
        tr(
            f"- **Taint**: firewall_enabled=`{taint.get('enabled')}`, tier=`{taint.get('tier')}`, "
            f"suspicious=`{taint.get('suspicious')}`, firewall_action=`{taint.get('firewall_action')}`",
            f"- **污点追踪**：防火墙开启=`{taint.get('enabled')}`，等级=`{taint.get('tier')}`，"
            f"可疑=`{taint.get('suspicious')}`，防火墙动作=`{taint.get('firewall_action')}`",
        )
    )
    lines.append(
        tr(
            f"- **Auto Tier**: risk=`{auto_tier.get('risk_tier')}`, escalation=`{auto_tier.get('escalation')}`, "
            f"review_mode=`{auto_tier.get('review_mode')}`, custom_rules=`allow:{auto_tier.get('custom_allow_count')}, "
            f"soft_deny:{auto_tier.get('custom_soft_deny_count')}, env:{auto_tier.get('has_environment_context')}`",
            f"- **Auto 风险分级**：风险=`{auto_tier.get('risk_tier')}`，升级动作=`{auto_tier.get('escalation')}`，"
            f"审查方式=`{auto_tier.get('review_mode')}`，自定义规则=`allow:{auto_tier.get('custom_allow_count')}, "
            f"soft_deny:{auto_tier.get('custom_soft_deny_count')}, env:{auto_tier.get('has_environment_context')}`",
        )
    )
    return "\n".join(lines)


__all__ = [
    "explain_permission_decision",
    "format_permission_explanation",
]
