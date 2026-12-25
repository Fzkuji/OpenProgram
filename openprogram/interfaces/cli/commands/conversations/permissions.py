"""Read-only diagnostics for the same rules used by tool enforcement."""
from __future__ import annotations

import json
from pathlib import Path
import sys

from openprogram.host._platform.language import said, tr
from openprogram.runtime.permissions.modes import PermissionRules
from openprogram.runtime.permissions.policy import explain_rules
from openprogram.runtime.permissions.rule import parse_rule

_DECISIONS = {'deny', 'ask', 'allow', 'unmatched'}


def _rules(path):
    value = json.loads(Path(path).read_bytes())
    if not isinstance(value, dict) or set(value) - {'allow', 'deny', 'ask'}:
        raise ValueError(tr('rules must be an object with allow, ask and deny lists', '规则必须是包含 allow、ask 和 deny 列表的对象'))
    for items in value.values():
        if not isinstance(items, list) or any(not isinstance(item, str) or not item.strip() for item in items):
            raise ValueError(tr('each rule list must contain nonempty strings', '每个规则列表只能包含非空字符串'))
        for item in items:
            parse_rule(item)
    return PermissionRules(**value)


def _case(rules, tool, args, expected=None):
    if not isinstance(tool, str) or not tool.strip() or not isinstance(args, dict):
        raise ValueError(tr('each operation requires a tool name and an args object', '每个操作都需要工具名称和 args 对象'))
    if expected is not None and (not isinstance(expected, str) or expected not in _DECISIONS):
        raise ValueError(tr('expected must be deny, ask, allow or unmatched', 'expected 必须是 deny、ask、allow 或 unmatched'))
    result = explain_rules(rules, tool, args)
    if expected is not None:
        result.update(expected=expected, passed=result['decision'] == expected)
    return result


def _live_rules(args) -> PermissionRules:
    from openprogram.runtime.permissions.rule import load_merged_rules
    from openprogram.state.user.config import read_config
    from openprogram.state.store.project import project_store as _projects

    use_global = bool(getattr(args, "use_global", False))
    project_id = getattr(args, "project", None)
    session_id = getattr(args, "session", None)
    if session_id:
        return load_merged_rules(session_id)

    merged = PermissionRules()
    cfg = read_config() or {}
    tools_cfg = cfg.get("tools") if isinstance(cfg, dict) else {}
    g_raw = tools_cfg.get("permission_rules") if isinstance(tools_cfg, dict) else {}
    if isinstance(g_raw, dict):
        for k in ("allow", "deny", "ask"):
            getattr(merged, k).extend(str(item) for item in (g_raw.get(k) or []) if str(item))

    if project_id and not use_global:
        if _projects.get_project(project_id) is None:
            raise ValueError(tr(f"Project not found: {project_id}", f"没有项目 {project_id}"))
        p_raw = (_projects.load_project_settings(project_id).get("permission_rules") or {})
        if isinstance(p_raw, dict):
            for k in ("allow", "deny", "ask"):
                getattr(merged, k).extend(str(item) for item in (p_raw.get(k) or []) if str(item))
    return merged


def run(args) -> int:
    try:
        action = args.permission_action
        if action == 'presets':
            from openprogram.runtime.permissions.presets import list_presets
            print(json.dumps({'scope': 'permission_rules', 'presets': list_presets()}, ensure_ascii=False, indent=2))
            return 0
        if action == 'status':
            from openprogram.runtime.permissions.audit import security_posture_summary
            print(json.dumps({'scope': 'security_posture', **security_posture_summary()}, ensure_ascii=False, indent=2))
            return 0
        if action == 'audit':
            from openprogram.runtime.permissions.audit import read_security_audit_events
            limit = int(getattr(args, 'limit', 50) or 50)
            sid = getattr(args, 'session', None)
            print(json.dumps({
                'scope': 'security_audit',
                'events': read_security_audit_events(limit=limit, session_id=sid),
            }, ensure_ascii=False, indent=2))
            return 0
        if action == 'apply-preset':
            from openprogram.runtime.permissions.presets import merge_preset_rules
            from openprogram.state.user.config import read_config, update_config
            from openprogram.state.store.project import project_store as _projects

            project_id = getattr(args, 'project', None)
            use_global = bool(getattr(args, 'use_global', False)) or not project_id
            if not use_global:
                if _projects.get_project(project_id) is None:
                    raise ValueError(tr(f'Project not found: {project_id}', f'没有项目 {project_id}'))
                settings = _projects.load_project_settings(project_id)
                merged, added_count = merge_preset_rules(settings.get('permission_rules'), args.preset_id)
                settings['permission_rules'] = merged
                _projects.save_project_settings(project_id, settings)
                scope_label = f'project:{project_id}'
            else:
                cfg = read_config() or {}
                tools_cfg = cfg.get('tools') if isinstance(cfg, dict) else {}
                existing = tools_cfg.get('permission_rules') if isinstance(tools_cfg, dict) else {}
                merged, added_count = merge_preset_rules(existing, args.preset_id)

                def _mutate(doc: dict) -> None:
                    tools = doc.get('tools')
                    if not isinstance(tools, dict):
                        tools = {}
                        doc['tools'] = tools
                    tools['permission_rules'] = merged

                update_config(_mutate)
                scope_label = 'global'
            print(json.dumps({
                'scope': scope_label,
                'preset_id': args.preset_id,
                'added_count': added_count,
                'rules': merged,
            }, ensure_ascii=False, indent=2))
            return 0

        if action == 'check':
            if getattr(args, 'rules', None):
                rules = _rules(args.rules)
            elif getattr(args, 'use_global', False) or getattr(args, 'project', None) or getattr(args, 'session', None):
                rules = _live_rules(args)
            else:
                raise ValueError(tr('provide --rules FILE, or one of --global / --project / --session',
                                    '请指定 --rules 文件，或 --global、--project、--session 之一'))
            result = _case(rules, args.tool, json.loads(args.args), args.expect)
            ok = result.get('passed', True)
        else:
            rules = _rules(args.rules)
            cases = json.loads(Path(args.cases).read_bytes())
            if not isinstance(cases, list) or not cases:
                raise ValueError(tr('cases must be a nonempty JSON array', 'cases 必须是非空的 JSON 数组'))
            results = []
            for case in cases:
                if not isinstance(case, dict) or set(case) != {'tool', 'args', 'expected'}:
                    raise ValueError(tr('each case must contain exactly tool, args and expected',
                                        '每个用例必须且只能包含 tool、args 和 expected'))
                if case['expected'] is None:
                    raise ValueError(tr('each case requires an expected decision', '每个用例都需要 expected 决定'))
                results.append(_case(rules, case['tool'], case['args'], case['expected']))
            passed = sum(item['passed'] for item in results)
            result = {'scope': 'permission_rules', 'passed': passed, 'total': len(results), 'cases': results}
            ok = passed == len(results)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if ok else 1
    except (ValueError, OSError) as exc:
        print(tr(f'Permission diagnostic error: {exc}', f'权限诊断出错：{said(exc)}'), file=sys.stderr)
        return 2
