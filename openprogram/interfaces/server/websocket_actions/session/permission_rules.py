"""Global and project permission rules: list, add, remove, presets, and dry-run tester."""
from __future__ import annotations

import asyncio
import json
import re

from openprogram.host._platform.language import said, tr


_GLOBAL_SCOPE_ID = "__global__"
_RULE_TOOL_PATTERN_RE = re.compile(r"[\w.*:?\-\[\]]+")


def _is_global(cmd: dict) -> bool:
    return (
        cmd.get("scope") == "global"
        or (cmd.get("project_id") or "").strip() == _GLOBAL_SCOPE_ID
    )


def _normalize_rules_dict(raw: dict | None) -> dict[str, list[str]]:
    r = raw if isinstance(raw, dict) else {}
    return {
        "allow": [str(item) for item in (r.get("allow") or []) if str(item)],
        "deny": [str(item) for item in (r.get("deny") or []) if str(item)],
        "ask": [str(item) for item in (r.get("ask") or []) if str(item)],
    }


def _global_rules() -> dict[str, list[str]]:
    from openprogram.state.user.config import read_config
    cfg = read_config() or {}
    tools_cfg = cfg.get("tools") if isinstance(cfg, dict) else None
    raw = tools_cfg.get("permission_rules") if isinstance(tools_cfg, dict) else None
    return _normalize_rules_dict(raw)


def _save_global_rules(rules: dict[str, list[str]]) -> dict[str, list[str]]:
    from openprogram.state.user.config import update_config
    clean = _normalize_rules_dict(rules)

    def _mutate(cfg: dict) -> None:
        tools = cfg.get("tools")
        if not isinstance(tools, dict):
            tools = {}
            cfg["tools"] = tools
        tools["permission_rules"] = clean

    updated = update_config(_mutate)
    tools_cfg = updated.get("tools") if isinstance(updated, dict) else {}
    return _normalize_rules_dict(
        tools_cfg.get("permission_rules") if isinstance(tools_cfg, dict) else None
    )


def _resolve_project_id(cmd: dict) -> str | None:
    pid = (cmd.get("project_id") or "").strip()
    if pid:
        return pid
    sid = (cmd.get("session_id") or "").strip()
    if not sid:
        return None
    try:
        from openprogram.state.store.project import project_store as _projects
        proj = _projects.project_for_session(sid) or _projects.get_default_project()
        return proj.id if proj else None
    except Exception:
        return None


def _project_rules(project_id: str) -> dict[str, list[str]]:
    from openprogram.state.store.project import project_store as _projects
    settings = _projects.load_project_settings(project_id)
    return _normalize_rules_dict(settings.get("permission_rules"))


def _broadcast_permission_rules(project_id: str, *, is_global: bool = False) -> None:
    """Broadcast updated permission rules so open rule panels refresh live."""
    from openprogram.interfaces.server import server as _s
    r = _global_rules() if is_global else _project_rules(project_id)
    _s._broadcast(json.dumps({"type": "permission_rules", "data": {
        "scope": "global" if is_global else "project",
        "project_id": _GLOBAL_SCOPE_ID if is_global else project_id,
        **r,
    }}))


async def _reply_permission_rules(ws, cmd: dict, *, add: bool | None = None):
    from openprogram.state.store.project import project_store as _projects
    from openprogram.runtime.permissions.rule import parse_rule

    is_global = _is_global(cmd)
    pid = _GLOBAL_SCOPE_ID if is_global else _resolve_project_id(cmd)
    response = {
        "scope": "global" if is_global else "project",
        "project_id": pid,
        "request_id": cmd.get("request_id"),
        "action": cmd.get("action"),
        "status": "ok",
    }
    try:
        if not is_global and (not pid or _projects.get_project(pid) is None):
            raise ValueError(tr("Project not found", "没有这个项目"))
        if add is not None:
            behavior, raw = cmd.get("behavior"), cmd.get("rule")
            if behavior not in ("allow", "deny", "ask") or not isinstance(raw, str):
                raise ValueError(tr("Invalid permission rule", "权限规则无效"))
            rule = raw.strip()
            if not rule or len(rule) > 8192:
                raise ValueError(tr("Invalid permission rule", "权限规则无效"))
            if add and not _RULE_TOOL_PATTERN_RE.fullmatch(parse_rule(rule).tool_name):
                raise ValueError(tr("Use ToolName or ToolName(pattern)", "请使用 ToolName 或 ToolName(pattern)"))
            rules = _global_rules() if is_global else _project_rules(pid)
            entries = rules[behavior]
            if add and rule not in entries:
                entries.append(rule)
            elif not add and rule in entries:
                entries.remove(rule)
            if is_global:
                saved = _save_global_rules(rules)
                if saved != rules:
                    raise OSError(tr("Permission rules could not be saved", "无法保存权限规则"))
                _broadcast_permission_rules(_GLOBAL_SCOPE_ID, is_global=True)
            else:
                settings = _projects.load_project_settings(pid)
                settings["permission_rules"] = rules
                _projects.save_project_settings(pid, settings)
                if _project_rules(pid) != rules:
                    raise OSError(tr("Permission rules could not be saved", "无法保存权限规则"))
                _broadcast_permission_rules(pid)
        current = _global_rules() if is_global else _project_rules(pid)
        response.update(current)
        if not is_global:
            response["global_rules"] = _global_rules()
    except (ValueError, OSError, TypeError) as exc:
        response.update(status="error", error=said(exc))
    await ws.send_text(json.dumps({"type": "permission_rules", "data": response}))


async def handle_list_permission_rules(ws, cmd: dict):
    await _reply_permission_rules(ws, cmd)


async def handle_add_permission_rule(ws, cmd: dict):
    await _reply_permission_rules(ws, cmd, add=True)


async def handle_remove_permission_rule(ws, cmd: dict):
    await _reply_permission_rules(ws, cmd, add=False)


async def handle_set_site_rule(ws, cmd: dict):
    """Allow, ask about or block one website in the global rules; no ``behavior`` takes the website out.

    One website has one rule for each tool that opens pages (``site_rules.TOOLS``)."""
    from openprogram.runtime.permissions import site_rules

    response = {
        "scope": "global", "project_id": _GLOBAL_SCOPE_ID, "request_id": cmd.get("request_id"),
        "action": cmd.get("action"), "status": "ok",
    }
    try:
        rules = _global_rules()
        typed = str(cmd.get("host") or "").strip()
        listed = {rule for entries in rules.values() for rule in entries}
        # A host the rules already name is taken as written there (``*.example.com``).
        known = any(site_rules.rule_for(tool, typed) in listed for tool in site_rules.TOOLS)
        changed = site_rules.with_site(rules, typed if known else site_rules.rule_host(typed),
                                       str(cmd.get("behavior") or "") or None)
        if changed != rules:
            if _save_global_rules(changed) != changed:
                raise OSError(tr("Permission rules could not be saved", "无法保存权限规则"))
            _broadcast_permission_rules(_GLOBAL_SCOPE_ID, is_global=True)
        response.update(changed)
    except (ValueError, OSError, TypeError) as exc:
        response.update(status="error", error=said(exc))
    await ws.send_text(json.dumps({"type": "permission_rules", "data": response}))


async def handle_list_permission_presets(ws, cmd: dict):
    from openprogram.runtime.permissions.presets import list_presets

    await ws.send_text(json.dumps({"type": "permission_presets", "data": {
        "request_id": cmd.get("request_id"),
        "action": cmd.get("action"),
        "status": "ok",
        "presets": list_presets(),
    }}))


async def handle_apply_permission_preset(ws, cmd: dict):
    from openprogram.state.store.project import project_store as _projects
    from openprogram.runtime.permissions.presets import merge_preset_rules

    is_global = _is_global(cmd)
    pid = _GLOBAL_SCOPE_ID if is_global else _resolve_project_id(cmd)
    preset_id = str(cmd.get("preset_id") or "").strip()
    response = {
        "scope": "global" if is_global else "project",
        "project_id": pid,
        "preset_id": preset_id,
        "request_id": cmd.get("request_id"),
        "action": cmd.get("action"),
        "status": "ok",
    }
    try:
        if not is_global and (not pid or _projects.get_project(pid) is None):
            raise ValueError(tr("Project not found", "没有这个项目"))
        current = _global_rules() if is_global else _project_rules(pid)
        merged, added_count = merge_preset_rules(current, preset_id)
        if is_global:
            saved = _save_global_rules(merged)
            if saved != merged:
                raise OSError(tr("Permission rules could not be saved", "无法保存权限规则"))
            _broadcast_permission_rules(_GLOBAL_SCOPE_ID, is_global=True)
        else:
            settings = _projects.load_project_settings(pid)
            settings["permission_rules"] = merged
            _projects.save_project_settings(pid, settings)
            if _project_rules(pid) != merged:
                raise OSError(tr("Permission rules could not be saved", "无法保存权限规则"))
            _broadcast_permission_rules(pid)
        response.update(merged)
        response["added_count"] = added_count
        if not is_global:
            response["global_rules"] = _global_rules()
    except (ValueError, OSError, TypeError) as exc:
        response.update(status="error", error=said(exc))
    await ws.send_text(json.dumps({"type": "permission_rules", "data": response}))


async def handle_test_permission_rule(ws, cmd: dict):
    from openprogram.state.store.project import project_store as _projects
    from openprogram.runtime.permissions.modes import PermissionRules
    from openprogram.runtime.permissions.policy import explain_rules

    is_global = _is_global(cmd)
    pid = _GLOBAL_SCOPE_ID if is_global else _resolve_project_id(cmd)
    tool_name = str(cmd.get("tool") or "").strip()
    raw_args = cmd.get("args")
    args = raw_args if isinstance(raw_args, dict) else {}
    response = {
        "scope": "global" if is_global else "project",
        "project_id": pid,
        "request_id": cmd.get("request_id"),
        "action": cmd.get("action"),
        "status": "ok",
    }
    try:
        if not tool_name:
            raise ValueError(tr("Tool name is required", "需要工具名称"))
        global_rules = _global_rules()
        proj_rules = {"allow": [], "deny": [], "ask": []}
        if not is_global and pid:
            if _projects.get_project(pid) is None:
                raise ValueError(tr("Project not found", "没有这个项目"))
            proj_rules = _project_rules(pid)
        combined = PermissionRules(
            allow=[*global_rules["allow"], *proj_rules["allow"]],
            deny=[*global_rules["deny"], *proj_rules["deny"]],
            ask=[*global_rules["ask"], *proj_rules["ask"]],
        )
        explained = explain_rules(combined, tool_name, args)
        for item in explained["matches"]:
            decision = item["decision"]
            rule_text = item["rule"]
            in_proj = rule_text in proj_rules.get(decision, ())
            in_glob = rule_text in global_rules.get(decision, ())
            item["source"] = "project" if (in_proj and not in_glob) else ("both" if (in_proj and in_glob) else "global")
        response.update(explained)
    except (ValueError, OSError, TypeError) as exc:
        response.update(status="error", error=said(exc))
    await ws.send_text(json.dumps({"type": "permission_rule_test", "data": response}))


async def handle_get_security_posture(ws, cmd: dict):
    from openprogram.runtime.permissions.audit import security_posture_summary

    response = {
        "request_id": cmd.get("request_id"),
        "action": cmd.get("action"),
        "status": "ok",
    }
    try:
        response.update(await asyncio.to_thread(security_posture_summary))
    except (ValueError, OSError, TypeError) as exc:
        response.update(status="error", error=said(exc))
    await ws.send_text(json.dumps({"type": "security_posture", "data": response}))


async def handle_list_security_audit_events(ws, cmd: dict):
    from openprogram.runtime.permissions.audit import read_security_audit_events

    raw_limit = cmd.get("limit", 50)
    session_id = cmd.get("session_id")
    response = {
        "request_id": cmd.get("request_id"),
        "action": cmd.get("action"),
        "status": "ok",
    }
    try:
        limit = int(raw_limit) if raw_limit is not None else 50
        sid = session_id.strip() if isinstance(session_id, str) and session_id.strip() else None
        response["events"] = await asyncio.to_thread(
            read_security_audit_events, limit=limit, session_id=sid)
    except (ValueError, OSError, TypeError) as exc:
        response.update(status="error", error=said(exc))
    await ws.send_text(json.dumps({"type": "security_audit_events", "data": response}))
