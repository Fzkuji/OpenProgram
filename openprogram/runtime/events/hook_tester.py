"""Pure, side-effect-free hook dry-run inspector (``/hooks test`` & ``POST /api/hooks/test``).

Inspects every matching user, project (including untrusted ``.openprogram/hooks.json``),
and plugin hook for a given event without executing side effects by default.
When ``execute=True`` is explicitly requested, runs only matched, enabled, trusted
hooks in bounded sandboxed dry-run mode on an isolated synthetic event.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import time
from typing import Any, Callable

from openprogram.host._platform.language import tr
from openprogram.runtime.events.bus import make_event
from openprogram.runtime.events.claude_hooks import (
    CLAUDE_EVENTS,
    condition_holds,
    hook_input,
    matches,
)
from openprogram.runtime.events.hook_handlers import (
    DEFAULT_AGENT_MAX_TURNS,
    DEFAULT_AGENT_TIMEOUT_S,
    DEFAULT_TIMEOUT_S,
    clamp_agent_max_turns,
    make_agent_gate,
    make_http_gate,
    make_prompt_gate,
)
from openprogram.runtime.events.hook_protocol import get_hook_directives, merge_hook_directives
from openprogram.runtime.events.registry import EVENTS
from openprogram.runtime.events.rule_engine import matches_condition
from openprogram.runtime.events.shell_hooks import (
    DEFAULT_SHELL_TIMEOUT_S,
    PROJECT_HOOKS_RELPATH,
    _MAX_PROJECT_HOOKS_BYTES,
    _cursor_event,
    _entry_cwd,
    _normalize_hooks_map,
    _parse_priority,
    _project_entry_cwd,
    clamp_hook_timeout,
    entry_shell,
    make_shell_gate,
)

_BUS_TO_CLAUDE = {bus: name for name, bus in CLAUDE_EVENTS.items()}
_EXECUTE_SHELL_TIMEOUT_CAP_S = 15.0
_EXECUTE_HTTP_TIMEOUT_CAP_S = 10.0
_EXECUTE_PROMPT_TIMEOUT_CAP_S = 15.0
_EXECUTE_AGENT_TIMEOUT_CAP_S = 30.0


def _redact(text: str) -> str:
    try:
        from openprogram.state.secrets.removal import remove_secrets

        return remove_secrets(text)
    except Exception:
        return text


def _summarize_target(entry: dict[str, Any], handler_type: str) -> str:
    if handler_type == "http":
        raw = str(entry.get("url") or "")
    elif handler_type in ("prompt", "agent"):
        raw = str(entry.get("prompt") or "")
    else:
        parts = [str(entry.get("command") or ""), *map(str, entry.get("args") or ())]
        raw = " ".join(part for part in parts if part)
    collapsed = " ".join(raw.split())
    redacted = _redact(collapsed)
    return redacted[:200] + ("…" if len(redacted) > 200 else "")


def _project_trust_status_readonly(hooks_path: Path, folder: Path) -> str:
    """Inspect trust status of ``hooks_path`` without mutating ``folder_trust`` state."""
    try:
        resolved_folder = folder.expanduser().resolve()
        resolved_file = hooks_path.resolve()
        if not resolved_file.is_file():
            return "missing"
        if not resolved_file.is_relative_to(resolved_folder):
            return "untrusted_escape"
    except OSError:
        return "untrusted"

    from openprogram.state.store.project import folder_trust

    if folder_trust._all_are_the_owners() or folder_trust.agreed_to(hooks_path):
        return "trusted"
    return "untrusted"


def _load_project_hooks_for_inspection(
    cwd: str,
) -> tuple[dict[str, list[dict[str, Any]]], str, str | None, list[str]]:
    """Return ``(normalized_map, trust_status, hooks_path_str, warnings)``."""
    warnings: list[str] = []
    if not cwd:
        return {}, "missing", None, warnings
    try:
        folder = Path(cwd).expanduser().resolve()
    except OSError:
        return {}, "missing", None, warnings
    hooks_path = folder / PROJECT_HOOKS_RELPATH
    if not hooks_path.exists() and not hooks_path.is_symlink():
        return {}, "missing", None, warnings
    trust_status = _project_trust_status_readonly(hooks_path, folder)
    if trust_status == "untrusted_escape":
        warnings.append(f"project hooks file {hooks_path} escapes project root {folder}")
        return {}, trust_status, str(hooks_path), warnings
    try:
        if hooks_path.stat().st_size > _MAX_PROJECT_HOOKS_BYTES:
            warnings.append(f"project hooks file {hooks_path} exceeds {_MAX_PROJECT_HOOKS_BYTES} bytes")
            return {}, trust_status, str(hooks_path), warnings
        raw = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        warnings.append(f"project hooks file {hooks_path} could not be parsed: {exc}")
        return {}, trust_status, str(hooks_path), warnings
    return _normalize_hooks_map(raw, label=f"project hooks ({hooks_path})"), trust_status, str(hooks_path), warnings


def _discover_plugin_hooks(cwd: str | None) -> list[dict[str, Any]]:
    from openprogram.models import part_ports

    provider = part_ports.filled("openprogram.runtime.events.hook_tester").get("list_plugin_hooks")
    if not callable(provider):
        return []
    try:
        rows = provider(cwd)
        return list(rows) if isinstance(rows, list) else []
    except Exception:
        return []


def _resolve_event_name(event_name: str) -> tuple[str | None, str | None]:
    raw = str(event_name or "").strip()
    if not raw:
        return None, None
    if raw in CLAUDE_EVENTS:
        return CLAUDE_EVENTS[raw], raw
    for cc_name, bus_name in CLAUDE_EVENTS.items():
        if cc_name.casefold() == raw.casefold():
            return bus_name, cc_name
    if raw in EVENTS:
        return raw, _BUS_TO_CLAUDE.get(raw)
    for bus_name in EVENTS:
        if bus_name.casefold() == raw.casefold():
            return bus_name, _BUS_TO_CLAUDE.get(bus_name)
    return None, None


def _build_synthetic_event(
    bus_event: str,
    *,
    tool_name: str,
    args: dict[str, Any],
    cwd: str,
    session_id: str,
    payload_overrides: dict[str, Any] | None,
):
    payload: dict[str, Any] = {
        "session_id": session_id,
        "working_dir": cwd,
        "cwd": cwd,
    }
    if tool_name:
        payload["tool"] = tool_name
        payload["args"] = dict(args)
        payload["tool_call_id"] = "dry-run-call"
    if bus_event == "turn.stop":
        payload.setdefault("stop_hook_active", False)
        payload.setdefault("last_text", "")
    elif bus_event in ("turn.before", "chat.before_send"):
        payload.setdefault("text", "")
    elif bus_event == "session.context":
        payload.setdefault("source", "startup")
    elif bus_event == "context.pre_compact":
        payload.setdefault("trigger", "manual")
    elif bus_event == "permission.request":
        payload.setdefault("approval_reason", "MODE_APPROVAL")
        payload.setdefault("risk_level", "medium")
    if isinstance(payload_overrides, dict):
        payload.update(payload_overrides)
    meta = {"session": session_id} if session_id else {}
    return make_event(bus_event, "system", payload, metadata=meta)


def _execute_dry_run_entry(
    entry: dict[str, Any],
    *,
    bus_event: str,
    event_kind: str,
    source: str,
    trust_status: str,
    cwd: str,
    ev,
    agent_runner: Callable[..., str] | None,
) -> dict[str, Any]:
    """Execute one matched, trusted hook in bounded dry-run mode on an isolated event clone."""
    clone = make_event(ev.type, ev.origin, dict(ev.payload), metadata=dict(ev.metadata))
    handler_type = str(entry.get("type") or "command").strip().lower() or "command"
    fail_closed = bool(entry.get("fail_closed") is True)
    started = time.monotonic()

    try:
        if handler_type == "command":
            runs_in = entry_shell(entry, f"dry-run: {bus_event}")
            if runs_in is None:
                return {"executed": False, "skipped_reason": "invalid shell/args configuration"}
            shell, cmd_args = runs_in
            timeout = min(
                clamp_hook_timeout(entry.get("timeout"), DEFAULT_SHELL_TIMEOUT_S),
                _EXECUTE_SHELL_TIMEOUT_CAP_S,
            )
            if trust_status == "community":
                from openprogram.state.paths import get_state_dir

                sbx_cwd = get_state_dir() / "sandbox_hook_cwd"
                sbx_cwd.mkdir(parents=True, exist_ok=True)
                hook_cwd: str | None = str(sbx_cwd)
                eff_sandbox = "required"
                eff_trust = "community"
            else:
                hook_cwd = _project_entry_cwd(entry, cwd) if source == "project" and cwd else (_entry_cwd(entry) or cwd or None)
                eff_sandbox = "auto"
                eff_trust = "project"
            gate = make_shell_gate(
                str(entry.get("command") or ""),
                timeout,
                shell=shell,
                args=cmd_args,
                sandbox=eff_sandbox,
                trust_level=eff_trust,
                cwd=hook_cwd,
                cursor_event=_cursor_event(entry),
                fail_closed=fail_closed,
            )
            reason = gate(clone)
        elif handler_type == "http":
            timeout = min(
                clamp_hook_timeout(entry.get("timeout"), DEFAULT_TIMEOUT_S),
                _EXECUTE_HTTP_TIMEOUT_CAP_S,
            )
            gate = make_http_gate(
                str(entry.get("url") or ""),
                timeout,
                headers=entry.get("headers"),
                allow_env_expansion=(source == "user"),
                fail_closed=fail_closed,
            )
            reason = gate(clone)
        elif handler_type == "prompt":
            timeout = min(
                clamp_hook_timeout(entry.get("timeout"), DEFAULT_TIMEOUT_S),
                _EXECUTE_PROMPT_TIMEOUT_CAP_S,
            )
            gate = make_prompt_gate(
                str(entry.get("prompt") or ""),
                timeout,
                fail_closed=fail_closed,
            )
            reason = gate(clone)
        elif handler_type == "agent":
            timeout = min(
                clamp_hook_timeout(entry.get("timeout"), DEFAULT_AGENT_TIMEOUT_S),
                _EXECUTE_AGENT_TIMEOUT_CAP_S,
            )
            gate = make_agent_gate(
                str(entry.get("prompt") or ""),
                timeout,
                max_turns=clamp_agent_max_turns(entry.get("max_turns"), DEFAULT_AGENT_MAX_TURNS),
                model=str(entry.get("model") or ""),
                fail_closed=fail_closed,
                hook_name=str(entry.get("name") or f"{source}:agent"),
                runner=agent_runner,
            )
            reason = gate(clone)
        else:
            return {"executed": False, "skipped_reason": f"unsupported hook type {handler_type!r}"}
    except Exception as exc:  # noqa: BLE001
        return {
            "executed": True,
            "allowed": not fail_closed,
            "decision": "deny" if fail_closed else "allow",
            "reason": _redact(str(exc)),
            "duration_ms": int((time.monotonic() - started) * 1000),
            "sandboxed": handler_type == "command",
        }

    directives = get_hook_directives(clone)
    merged = merge_hook_directives(directives) if directives else None
    if reason:
        decision = "deny"
        allowed = False
    elif merged is not None and merged.decision in ("ask", "allow", "deny"):
        decision = merged.decision
        allowed = decision != "deny"
    else:
        decision = "allow" if event_kind == "gate" else "notify"
        allowed = True
    return {
        "executed": True,
        "allowed": allowed,
        "decision": decision,
        "reason": _redact(str(reason or (merged.reason if merged is not None else ""))) or None,
        "duration_ms": int((time.monotonic() - started) * 1000),
        "sandboxed": handler_type == "command",
        "directive": (
            {
                "decision": merged.decision,
                "reason": _redact(merged.reason) if merged.reason else None,
                "continue": merged.continue_run,
                "stop_reason": _redact(merged.stop_reason) if merged.stop_reason else None,
                "has_updated_input": merged.updated_input is not None,
                "has_additional_context": bool(merged.additional_context),
            }
            if merged is not None
            else None
        ),
    }


def dry_run_hooks(
    event_name: str,
    *,
    tool_name: str = "",
    args: dict[str, Any] | None = None,
    cwd: str | None = None,
    session_id: str = "",
    execute: bool = False,
    hooks_config: dict[str, Any] | None = None,
    plugin_hooks: list[dict[str, Any]] | None = None,
    agent_runner: Callable[..., str] | None = None,
    payload_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Inspect all user, project, and plugin hooks for *event_name* without side effects.

    Pass ``execute=True`` explicitly to run matched, enabled, trusted hooks in
    bounded sandboxed dry-run mode against a synthetic event.
    """
    bus_event, claude_event = _resolve_event_name(event_name)
    if bus_event is None or bus_event not in EVENTS:
        known = sorted(set(CLAUDE_EVENTS.keys()) | set(EVENTS.keys()))
        report: dict[str, Any] = {
            "ok": False,
            "error": f"Unknown hook event: {event_name!r}",
            "event": event_name,
            "known_events": known,
            "hooks": [],
        }
        report["markdown"] = format_hook_test_report(report)
        return report

    spec = EVENTS[bus_event]
    tool_args = dict(args or {}) if isinstance(args, dict) else {}
    eff_cwd = ""
    if isinstance(cwd, str) and cwd.strip():
        eff_cwd = os.path.expanduser(cwd.strip())
    else:
        try:
            from openprogram.state.paths import configured_workdir

            eff_cwd = str(configured_workdir() or os.getcwd())
        except Exception:
            eff_cwd = os.getcwd()

    ev = _build_synthetic_event(
        bus_event,
        tool_name=str(tool_name or "").strip(),
        args=tool_args,
        cwd=eff_cwd,
        session_id=str(session_id or ""),
        payload_overrides=payload_overrides,
    )

    warnings: list[str] = []
    # Collect candidates as (source_order, source, trust_status, entry)
    candidates: list[tuple[int, str, str, dict[str, Any]]] = []

    # 1) User config hooks
    if hooks_config is None:
        from openprogram.state.user import config as user_config

        raw_user_hooks = (user_config.read_config() or {}).get("hooks") or {}
    else:
        raw_user_hooks = hooks_config
    user_map = _normalize_hooks_map(raw_user_hooks, label="user hooks")
    for entry in user_map.get(bus_event, ()):
        candidates.append((0, "user", "trusted", entry))

    # 2) Project-scoped .openprogram/hooks.json (inspected even when untrusted!)
    project_map, project_trust, project_hooks_path, project_warnings = _load_project_hooks_for_inspection(eff_cwd)
    warnings.extend(project_warnings)
    for entry in project_map.get(bus_event, ()):
        candidates.append((1, "project", project_trust, entry))

    # 3) Plugin hooks
    raw_plugin_rows = list(plugin_hooks) if plugin_hooks is not None else _discover_plugin_hooks(eff_cwd)
    for row in raw_plugin_rows:
        if not isinstance(row, dict):
            continue
        raw_ev = str(row.get("event") or "")
        mapped_ev = CLAUDE_EVENTS.get(raw_ev, raw_ev)
        if mapped_ev != bus_event:
            continue
        entry = row.get("entry")
        if not isinstance(entry, dict):
            continue
        pname = str(row.get("plugin") or "plugin")
        ptrust = str(row.get("trust_status") or "community")
        candidates.append((2, f"plugin:{pname}", ptrust, entry))

    # Evaluate each candidate in EventBus priority order
    indexed = list(enumerate(candidates))
    indexed.sort(key=lambda pair: (_parse_priority(pair[1][3]), pair[1][0], pair[0]))

    results: list[dict[str, Any]] = []
    would_block = False
    block_reasons: list[str] = []

    for _, (_src_ord, source, trust_status, entry) in indexed:
        handler_type = str(entry.get("type") or "command").strip().lower() or "command"
        enabled = entry.get("enabled") is not False
        run_async = entry.get("async") is True
        fail_closed = False if run_async else bool(entry.get("fail_closed") is True)
        priority = _parse_priority(entry)
        matcher = str(entry.get("matcher") or "")
        if_rule = str(entry.get("if") or "")
        when_cond = entry.get("when") or entry.get("match")
        when_cond = when_cond if isinstance(when_cond, dict) else {}
        cursor_ev = _cursor_event(entry)

        if cursor_ev:
            from openprogram.runtime.events.cursor_hooks import fits as cursor_fits

            matcher_ok = bool(cursor_fits(cursor_ev, matcher, ev))
        else:
            matcher_ok = bool(matches(matcher, ev))
        if_ok = bool(condition_holds(if_rule, ev)) if if_rule else True
        when_ok = bool(matches_condition(ev, when_cond)) if when_cond else True
        matched = matcher_ok and if_ok and when_ok

        default_t = (
            DEFAULT_AGENT_TIMEOUT_S
            if handler_type == "agent"
            else (DEFAULT_TIMEOUT_S if handler_type in ("http", "prompt") else DEFAULT_SHELL_TIMEOUT_S)
        )
        timeout_s = clamp_hook_timeout(entry.get("timeout"), default_t)
        max_turns = clamp_agent_max_turns(entry.get("max_turns"), DEFAULT_AGENT_MAX_TURNS) if handler_type == "agent" else None
        model = str(entry.get("model") or "").strip() if handler_type == "agent" else ""
        hook_name = str(entry.get("name") or f"{source}:{handler_type}").strip()

        skip_reason: str | None = None
        effective_kind = spec.kind
        trusted = trust_status in {"trusted", "verified", "community"}

        if spec.kind == "transform":
            effective_kind = "skipped"
            skip_reason = f"transform event {bus_event} does not support {handler_type} hooks"
        elif handler_type == "prompt" and spec.kind != "gate":
            effective_kind = "skipped"
            skip_reason = "prompt hooks only run on gate events"
        elif not enabled:
            skip_reason = "disabled"
        elif not trusted:
            skip_reason = (
                "project hooks file is untrusted (review and trust via /trust)"
                if source == "project"
                else f"{source} is untrusted"
            )
        elif not matcher_ok:
            skip_reason = f"matcher {matcher!r} did not match"
        elif not if_ok:
            skip_reason = f"if condition {if_rule!r} did not match"
        elif not when_ok:
            skip_reason = "when condition did not match"
        elif spec.kind == "gate" and run_async and handler_type in ("command", "http", "agent"):
            effective_kind = "notify"

        would_run = bool(enabled and trusted and matched and effective_kind != "skipped")

        execution_info = None
        if execute:
            if not would_run:
                execution_info = {
                    "executed": False,
                    "skipped_reason": skip_reason or "hook would not run",
                }
            else:
                execution_info = _execute_dry_run_entry(
                    entry,
                    bus_event=bus_event,
                    event_kind=effective_kind,
                    source=source,
                    trust_status=trust_status,
                    cwd=eff_cwd,
                    ev=ev,
                    agent_runner=agent_runner,
                )
                if execution_info.get("executed") and execution_info.get("allowed") is False:
                    would_block = True
                    if execution_info.get("reason"):
                        block_reasons.append(str(execution_info["reason"]))

        results.append({
            "source": source,
            "name": hook_name,
            "event": bus_event,
            "claude_event": claude_event,
            "handler_type": handler_type,
            "target": _summarize_target(entry, handler_type),
            "enabled": enabled,
            "trust_status": trust_status,
            "matcher": matcher,
            "matcher_matched": matcher_ok,
            "if_rule": if_rule,
            "if_matched": if_ok,
            "when_matched": when_ok,
            "matched": matched,
            "priority": priority,
            "fail_closed": fail_closed,
            "async": run_async,
            "timeout": timeout_s,
            "max_turns": max_turns,
            "model": model,
            "effective_kind": effective_kind,
            "would_run": would_run,
            "skip_reason": skip_reason,
            "execution": execution_info,
        })

    untrusted_count = sum(1 for r in results if r["trust_status"] not in {"trusted", "verified", "community"})
    matched_count = sum(1 for r in results if r["matched"])
    would_run_count = sum(1 for r in results if r["would_run"])

    report = {
        "ok": True,
        "event": bus_event,
        "claude_event": claude_event,
        "event_kind": spec.kind,
        "tool": str(tool_name or "").strip() or None,
        "args": tool_args,
        "cwd": eff_cwd,
        "session_id": session_id or None,
        "execute": bool(execute),
        "project_hooks_path": project_hooks_path,
        "project_trust_status": project_trust,
        "total_hooks": len(results),
        "matched_count": matched_count,
        "would_run_count": would_run_count,
        "untrusted_count": untrusted_count,
        "would_block": would_block if execute else None,
        "block_reasons": block_reasons if execute else [],
        "warnings": warnings,
        "sample_input": hook_input(ev),
        "hooks": results,
    }
    report["markdown"] = format_hook_test_report(report)
    return report


def format_hook_test_report(report: dict[str, Any], *, markdown: bool = True) -> str:
    """Format a :func:`dry_run_hooks` report into readable Markdown or plain text."""
    if not report.get("ok"):
        err = str(report.get("error") or "Unknown error")
        return tr(f"Hook test failed: {err}", f"Hook 测试失败：{err}")

    event_label = report.get("claude_event") or report.get("event")
    bus_event = report.get("event")
    tool = report.get("tool")
    mode_lbl = tr("sandboxed execute", "沙箱试运行") if report.get("execute") else tr("dry-run (no side effects)", "仅预检（无副作用）")
    title = tr(f"Hooks Test: `{event_label}` (`{bus_event}`)", f"Hook 预检：`{event_label}`（`{bus_event}`）")
    lines = [f"### {title}" if markdown else title]
    tool_part = f", tool=`{tool}`" if tool else ""
    lines.append(
        tr(
            f"- **Mode**: {mode_lbl}{tool_part} · **Kind**: `{report.get('event_kind')}`",
            f"- **模式**：{mode_lbl}{tool_part} · **类型**：`{report.get('event_kind')}`",
        )
    )
    lines.append(
        tr(
            f"- **Summary**: {report.get('total_hooks')} total, {report.get('matched_count')} matched, "
            f"{report.get('would_run_count')} would run, {report.get('untrusted_count')} untrusted",
            f"- **汇总**：共 {report.get('total_hooks')} 条，匹配 {report.get('matched_count')} 条，"
            f"将运行 {report.get('would_run_count')} 条，未信任 {report.get('untrusted_count')} 条",
        )
    )
    if report.get("execute"):
        verdict_txt = tr("BLOCKED", "拦截") if report.get("would_block") else tr("ALLOWED", "放行")
        lines.append(tr(f"- **Execution Verdict**: `{verdict_txt}`", f"- **试运行结论**：`{verdict_txt}`"))
    for warning in report.get("warnings") or ():
        lines.append(tr(f"- **Warning**: {warning}", f"- **警告**：{warning}"))

    hooks = report.get("hooks") or []
    if not hooks:
        lines.append("")
        lines.append(tr("No hooks configured for this event.", "此事件没有配置任何 Hook。"))
        return "\n".join(lines)

    lines.append("")
    lines.append(tr("#### Hooks", "#### Hook 明细"))
    for idx, item in enumerate(hooks, 1):
        status = "RUN" if item.get("would_run") else "SKIP"
        flags = [f"type={item.get('handler_type')}", f"source={item.get('source')}", f"trust={item.get('trust_status')}", f"priority={item.get('priority')}"]
        if item.get("fail_closed"):
            flags.append("fail_closed")
        if item.get("async"):
            flags.append("async")
        if item.get("matcher"):
            flags.append(f"matcher={item.get('matcher')}")
        if item.get("if_rule"):
            flags.append(f"if={item.get('if_rule')}")
        if item.get("max_turns") is not None:
            flags.append(f"max_turns={item.get('max_turns')}")
        if item.get("model"):
            flags.append(f"model={item.get('model')}")
        tail = f" ({item.get('skip_reason')})" if item.get("skip_reason") else ""
        exec_info = item.get("execution")
        if isinstance(exec_info, dict) and exec_info.get("executed"):
            dec = exec_info.get("decision")
            why = f": {exec_info.get('reason')}" if exec_info.get("reason") else ""
            tail += f" => `{dec}`{why} [{exec_info.get('duration_ms')}ms]"
        lines.append(f"{idx}. [{status}] `{item.get('name')}` ({', '.join(flags)}): `{item.get('target')}`{tail}")
    return "\n".join(lines)


__all__ = [
    "dry_run_hooks",
    "format_hook_test_report",
]
