"""Metadata-only permission-check events; no tool argument text is collected.

Policy checks also run while constructing manifests and reconciling waits.
These events describe checks, not completed execution, and may repeat.
The existing event bus supplies timestamps, best-effort delivery and retention.
"""
from __future__ import annotations

import json
from contextlib import suppress
from pathlib import Path

from openprogram.host._platform.filesystem import filesystem_path, remove_file, replace_file

_SECURITY_AUDIT_TYPES = frozenset({
    "security.permission_denied",
    "security.risky_tool_delegated",
    "security.path_violation",
    "sandbox.violation",
})
_SAFE_AUDIT_KEYS = (
    "session_id",
    "tool",
    "layer",
    "reason_code",
    "source",
    "authority",
    "reason",
)


def _record_chain(
    *,
    action: str,
    outcome: str = "denied",
    session_id: str | None = None,
    resource: str | None = None,
    metadata: dict[str, object] | None = None,
) -> None:
    try:
        from openprogram.state.audit_chain import get_audit_chain_store

        get_audit_chain_store().append(
            category="security",
            action=action,
            outcome=outcome,
            resource=resource,
            metadata={"session_id": session_id or "", **(metadata or {})},
        )
    except Exception:
        import logging

        logging.getLogger(__name__).debug("audit chain mirror append failed", exc_info=True)


def log_delegated_risky_tool(
    session_id: str,
    tool_name: str,
    source: str,
    authority_tier: str,
) -> None:
    """Record a delegated risky-tool check allowed by bypass or an allow rule."""
    from openprogram.runtime.events import emit_safe

    emit_safe(
        "security.risky_tool_delegated",
        "system",
        {
            "session_id": session_id,
            "tool": tool_name,
            "source": source,
            "authority": authority_tier,
        },
        metadata={"session": session_id} if session_id else None,
    )
    _record_chain(
        action="security.risky_tool_delegated",
        outcome="allowed",
        session_id=session_id,
        resource=tool_name,
        metadata={"source": source, "authority": authority_tier},
    )


def log_path_safety_violation(
    session_id: str,
    tool_name: str,
    violation_reason: str,
) -> None:
    """Record a fixed policy reason without the path or other arguments."""
    from openprogram.runtime.events import emit_safe

    emit_safe(
        "security.path_violation",
        "system",
        {
            "session_id": session_id,
            "tool": tool_name,
            "reason": violation_reason,
        },
        metadata={"session": session_id} if session_id else None,
    )
    _record_chain(
        action="security.path_violation",
        outcome="denied",
        session_id=session_id,
        resource=tool_name,
        metadata={"reason": violation_reason},
    )


def log_permission_denied(
    session_id: str,
    tool_name: str,
    layer: str,
    reason_code: str,
) -> None:
    """Record a metadata-only permission refusal without any argument text."""
    from openprogram.runtime.events import emit_safe

    emit_safe(
        "security.permission_denied",
        "system",
        {
            "session_id": session_id,
            "tool": tool_name,
            "layer": layer,
            "reason_code": reason_code,
        },
        metadata={"session": session_id} if session_id else None,
    )
    _record_chain(
        action="security.permission_denied",
        outcome="denied",
        session_id=session_id,
        resource=tool_name,
        metadata={"layer": layer, "reason_code": reason_code},
    )


def _sanitized_audit_record(record: dict) -> dict | None:
    ev_type = record.get("type")
    if ev_type not in _SECURITY_AUDIT_TYPES:
        return None
    raw_payload = record.get("payload")
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    meta = record.get("metadata") if isinstance(record.get("metadata"), dict) else {}
    out: dict[str, object] = {
        "ts": float(record.get("ts") or 0.0),
        "type": ev_type,
    }
    for key in _SAFE_AUDIT_KEYS:
        val = payload.get(key)
        if isinstance(val, str) and val:
            out[key] = val
    if "session_id" not in out and isinstance(meta.get("session"), str) and meta["session"]:
        out["session_id"] = meta["session"]
    if ev_type == "sandbox.violation" and "reason_code" not in out:
        out["reason_code"] = "SANDBOX_VIOLATION"
        out.setdefault("layer", "sandbox")
    return out


def _security_event(line: str) -> dict | None:
    """What may be shown of a line of an event log; None when it is no security event."""
    if '"security.' not in line and '"sandbox.violation"' not in line:
        return None
    try:
        record = json.loads(line)
    except ValueError:
        return None
    return _sanitized_audit_record(record) if isinstance(record, dict) else None


def read_security_audit_events(
    *,
    limit: int = 50,
    session_id: str | None = None,
) -> list[dict]:
    """Read recent metadata-only security audit events from shared and session logs."""
    from openprogram.state.paths import get_state_dir
    from openprogram.state.store.session.files.placement import iter_session_dirs

    cap = max(1, min(int(limit), 200))
    base = Path(get_state_dir())
    candidates: list[Path] = []
    shared_log = base / "logs" / "events.jsonl"
    if shared_log.is_file():
        candidates.append(shared_log)

    session_logs: list[tuple[float, Path]] = []
    for sid, folder in iter_session_dirs(base / "projects"):
        if session_id and sid != session_id:
            continue
        log_path = folder / "events.jsonl"
        try:
            session_logs.append((log_path.stat().st_mtime, log_path))
        except OSError:
            continue    # no event of this conversation was recorded
    session_logs.sort(key=lambda item: item[0], reverse=True)
    candidates.extend(path for _, path in session_logs[:40])

    entries: list[dict] = []
    for path in candidates:
        found: list[dict] = []
        try:
            with open(path, encoding="utf-8", errors="replace") as handle:
                # Line by line: an event log holds up to five megabytes.
                for line in handle:
                    cleaned = _security_event(line)
                    if cleaned is None:
                        continue
                    if session_id and cleaned.get("session_id") != session_id:
                        continue
                    found.append(cleaned)
        except OSError:
            continue
        entries.extend(found)

    entries.sort(key=lambda item: float(item.get("ts") or 0.0), reverse=True)
    return entries[:cap]


def forget_event_text(folder: str | Path) -> None:
    """Leave of a conversation's event log only what :func:`read_security_audit_events` shows.

    A line of it can hold a message, the arguments of a call or its result, and
    none says of which message it is, so after a purge all of them go.
    """
    log = Path(folder) / "events.jsonl"
    aside = log.with_name("events.jsonl.purged")

    def shorten(path: Path) -> None:
        try:
            with open(filesystem_path(path), encoding="utf-8", errors="replace") as handle:
                kept = [event for line in handle if (event := _security_event(line)) is not None]
        except FileNotFoundError:
            return
        if kept:
            with open(filesystem_path(log), "a", encoding="utf-8") as handle:
                handle.write("".join(json.dumps(
                    {"ts": event.pop("ts"), "type": event.pop("type"), "payload": event}, ensure_ascii=False) + "\n"
                    for event in kept))
        remove_file(path)

    shorten(aside)      # of a purge that was cut off
    # Whoever writes an event opens the file by its name, so what is written meanwhile goes into a new one. That one is
    # short, so nothing is moved to ``.1`` after it was read.
    with suppress(FileNotFoundError):
        replace_file(log, aside)
    shorten(log.with_name("events.jsonl.1"))
    shorten(aside)


def security_posture_summary() -> dict:
    """Summarize the live instance's control-plane, sandbox, and rule posture."""
    from openprogram.runtime.permissions.modes import global_default_permission
    from openprogram.state.sandbox import settings as sandbox_settings
    from openprogram.state.user.config import read_config
    from openprogram.state.paths import get_state_dir

    cfg = read_config() or {}
    sandbox_cfg = cfg.get("sandbox") if isinstance(cfg.get("sandbox"), dict) else {}
    tools_cfg = cfg.get("tools") if isinstance(cfg.get("tools"), dict) else {}
    rules_cfg = tools_cfg.get("permission_rules") if isinstance(tools_cfg.get("permission_rules"), dict) else {}

    state_dir = Path(get_state_dir())
    has_web_token = (state_dir / "web" / "token").is_file()

    mode = str(sandbox_cfg.get("mode") or sandbox_settings.MODE_OFF)
    sandbox_active = mode in (sandbox_settings.MODE_AUTO, sandbox_settings.MODE_WORKSPACE_WRITE)

    deny_rules = [str(r) for r in (rules_cfg.get("deny") or []) if str(r).strip()]
    ask_rules = [str(r) for r in (rules_cfg.get("ask") or []) if str(r).strip()]
    has_global_guardrails = bool(deny_rules or ask_rules)

    deny_read = sandbox_cfg.get("deny_read")
    effective_deny_read = (
        [str(p) for p in deny_read if str(p)]
        if isinstance(deny_read, list)
        else list(sandbox_settings.DEFAULT_DENY_READ)
    )
    protects_tokens = any("/web/" in p for p in effective_deny_read)
    protects_env = any(".env" in p for p in effective_deny_read)

    net_enabled = bool(sandbox_cfg.get("network", False))
    net_domains = sandbox_cfg.get("network_domains")

    checks = [
        {
            "id": "control_plane_auth",
            "status": "pass" if has_web_token else "optional",
            "label": "Control-plane owner authentication",
            "label_zh": "控制面 Owner 令牌鉴权",
            "detail": (
                "Web owner token active; agent rules locked against self-modification"
                if has_web_token
                else "Web token file not created yet"
            ),
            "detail_zh": (
                "已启用 Owner 持票鉴权，并禁止 Agent 通过框架命令自改权限策略"
                if has_web_token
                else "Web 令牌将在服务启动后自动生成"
            ),
        },
        {
            "id": "os_sandbox",
            "status": "pass" if sandbox_active else "optional",
            "label": "OS process sandbox",
            "label_zh": "操作系统进程沙箱",
            "detail": (
                f"Active default sandbox mode: {mode}"
                if sandbox_active
                else "Off by default (toggle per conversation)"
            ),
            "detail_zh": (
                f"全局默认沙箱已启用：{mode}"
                if sandbox_active
                else "默认关闭（可在单对话中按需开启）"
            ),
        },
        {
            "id": "global_rules",
            "status": "pass" if has_global_guardrails else "optional",
            "label": "Global guardrail rules",
            "label_zh": "全局防护规则",
            "detail": (
                f"{len(deny_rules)} deny rule(s), {len(ask_rules)} ask rule(s) active globally"
                if has_global_guardrails
                else "No custom global rules configured"
            ),
            "detail_zh": (
                f"全局已生效 {len(deny_rules)} 条拦截规则、{len(ask_rules)} 条询问规则"
                if has_global_guardrails
                else "未配置自定义全局规则（按需从下方预设应用）"
            ),
        },
        {
            "id": "credential_read_protection",
            "status": "pass" if (protects_tokens and protects_env) else "optional",
            "label": "Credential & secret read masking",
            "label_zh": "凭据与密钥读取屏蔽",
            "detail": f"{len(effective_deny_read)} deny-read globs configured for sandboxed commands",
            "detail_zh": f"已为沙箱进程配置 {len(effective_deny_read)} 条敏感读取屏蔽规则",
        },
        {
            "id": "sandbox_network",
            "status": "pass" if (not net_enabled or isinstance(net_domains, dict)) else "optional",
            "label": "Sandbox network isolation",
            "label_zh": "沙箱出站网络隔离",
            "detail": (
                "Network egress blocked inside sandbox"
                if not net_enabled
                else (
                    "Egress filtered by domain allow/deny proxy map"
                    if isinstance(net_domains, dict)
                    else "Unfiltered sandbox network enabled (daemon sockets remain blocked)"
                )
            ),
            "detail_zh": (
                "沙箱内默认断网（高安全隔离）"
                if not net_enabled
                else (
                    "已通过受管域名白名单代理过滤出站请求"
                    if isinstance(net_domains, dict)
                    else "沙箱允许网络出站（已屏蔽高危守护进程 socket）"
                )
            ),
        },
    ]

    if sandbox_active and has_global_guardrails and has_web_token and protects_tokens:
        level = "hardened"
    elif has_global_guardrails or sandbox_active:
        level = "standard"
    else:
        level = "permissive"

    return {
        "level": level,
        "default_permission_mode": global_default_permission(),
        "sandbox_mode": mode,
        "checks": checks,
    }
