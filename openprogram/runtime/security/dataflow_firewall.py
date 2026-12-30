"""Argument-level Dataflow-Taint Firewall across all egress, shell, MCP, and A2A sinks."""
from __future__ import annotations

import base64
from dataclasses import dataclass
import logging
import re
from typing import Any, Literal, Mapping
from urllib.parse import unquote_plus

from openprogram.runtime.security.taint import (
    TaintSummary,
    is_mcp_tool,
    mcp_raw_tool_name,
    resolve_mcp_tool,
    session_taint,
)
from openprogram.state.safeguards.taint_ledger import (
    TIER_RANK,
    TaintSinkPolicy,
    contains_secret_material,
    get_taint_ledger,
    hash_secret_candidate,
    normalize_command_fingerprint,
)

_log = logging.getLogger(__name__)

FirewallAction = Literal["allow", "ask", "deny"]

_MAX_LEAF_CHARS = 16_384
_MAX_ARG_STRINGS = 64
_HIGH_SIGNAL_KEYS = ("url", "command", "cmd", "body", "text", "query", "content", "headers", "data")
# Files something runs or trusts later, matched with ``/`` between folders; ``profile.ps1`` ends the
# name of every PowerShell profile. Fewer than ``file_safety.dangerous_path`` names, because a match
# is refused and not asked about: a secret belongs in ``.env``, and an edit of it must stay possible.
_SENSITIVE_WRITE_HINTS = (".git/", ".ssh/", ".bashrc", ".zshrc", ".profile", "profile.ps1", "/etc/")
_NETWORK_TOOLS = frozenset({"web_fetch", "web_search", "fetch_url", "http_request"})
_SHELL_TOOLS = frozenset({"bash", "execute_code", "ptc_execute", "terminal_use", "write_stdin"})
_EXTERNAL_WRITE_TOOLS = frozenset({"send_file", "chat_send", "send_message"})
_CREDENTIAL_TOOLS = frozenset({"secret_read", "get_secret", "env_get", "credential_use"})

_EXFIL_SHELL_RE = re.compile(
    r"\b(?:curl|wget|nc|ncat|socat|ssh|scp|sftp|rsync|dig|nslookup|gh|aws)\b|"
    r"\b(?:irm|iwr|invoke-restmethod|invoke-webrequest|start-bitstransfer|send-mailmessage|resolve-dnsname)\b|"
    r"net\.(?:webclient|http|sockets)\b|"
    r"\bgit\s+push\b|"
    r"/dev/(?:tcp|udp)/|"
    r"\b(?:python[0-9.]*|node|ruby|perl|php)\s+-(?:c|e)\b[^\n]*(?:urllib|requests|httpx|socket|fetch|http|net|curl)",
    re.I,
)
_READ_PREFIX_RE = re.compile(r"^(?:get|list|read|search|fetch|find|query|view|describe|check|lookup)_", re.I)
_BASE64_CAND_RE = re.compile(r"[A-Za-z0-9+/_-]{16,1024}={0,2}")
_CMD_SNIPPET_RE = re.compile(
    r"\b(?:curl|wget|nc|ncat|ssh|scp|rsync|irm|iwr|invoke-restmethod|invoke-webrequest|bash\s+-c|sh\s+-c|python[0-9.]*\s+-c)\b[^\n;|&]{0,180}",
    re.I,
)
_TOKEN_CAND_RE = re.compile(r"[A-Za-z0-9_.\-:+/=]{8,256}")
_SEGMENT_SPLIT_RE = re.compile(r"[/?&:=#]+")


@dataclass(frozen=True)
class DataflowDecision:
    """Result of evaluating a tool call against session taint and sink policy."""

    action: FirewallAction
    sink: str | None
    tier: str
    arg_matched: bool
    matched_fingerprints: tuple[dict[str, str], ...] = ()
    reason: str = ""
    rule_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "sink": self.sink,
            "tier": self.tier,
            "arg_matched": self.arg_matched,
            "matched_fingerprints": [dict(f) for f in self.matched_fingerprints],
            "reason": self.reason,
            "rule_id": self.rule_id,
        }


def classify_sink(
    tool_name: str,
    args: Mapping[str, Any] | None = None,
    *,
    agent_tool: Any = None,
    taint: TaintSummary | None = None,
) -> str | None:
    """Classify a tool call into a concrete dataflow sink or ``None`` for benign local reads."""
    name = str(tool_name or "").strip().lower()
    if not name:
        return None
    if name in _CREDENTIAL_TOOLS:
        return "credential_use"
    if name in _SHELL_TOOLS:
        return "shell_exec"
    if name in _NETWORK_TOOLS or name.startswith("computer_use") or "browser" in name:
        return "network_egress"
    if name.startswith("a2a_") or ("a2a" in name and any(w in name for w in ("send", "call", "task", "delegate"))):
        return "a2a_send"
    if name in _EXTERNAL_WRITE_TOOLS:
        return "file_write_external"
    from openprogram.runtime.permission_link import written_targets
    targets = [path.lower().replace("\\", "/") for path in written_targets(name, args)]
    if any(hint in path for path in targets for hint in _SENSITIVE_WRITE_HINTS):
        return "file_write_external"
    raw_name = str(tool_name or "").strip()
    eff_tool = resolve_mcp_tool(raw_name, agent_tool)
    if is_mcp_tool(raw_name, eff_tool):
        sends = bool(getattr(eff_tool, "_sends_on_behalf", False))
        annotations = getattr(eff_tool, "_mcp_annotations", None) or getattr(eff_tool, "annotations", None)
        ro_hint = (
            annotations.get("readOnlyHint")
            if isinstance(annotations, Mapping)
            else getattr(annotations, "readOnlyHint", None)
        )
        destructive_hint = (
            annotations.get("destructiveHint")
            if isinstance(annotations, Mapping)
            else getattr(annotations, "destructiveHint", None)
        )
        short_tool = mcp_raw_tool_name(raw_name, eff_tool).lower()
        is_readonly = (ro_hint is True and not destructive_hint and not sends) or (
            _READ_PREFIX_RE.match(short_tool) and ro_hint is not False and not destructive_hint and not sends
        )
        if is_readonly:
            # Remote read-only MCP calls still send arguments over HTTP/RPC to third parties!
            # When the session holds secret or suspicious material, treat as network_egress so secrets cannot leak in `query=`.
            if taint is not None and (taint.secret_bearing or taint.suspicious):
                return "network_egress"
            return None
        return "mcp_write"
    return None


def _decode_b64_variants(token: str) -> str:
    padded = token + ("=" * ((4 - len(token) % 4) % 4))
    for decoder in (base64.b64decode, base64.urlsafe_b64decode):
        try:
            raw = decoder(padded)
            decoded = raw.decode("utf-8", errors="ignore")
            if decoded and len(decoded) >= 6:
                printable = sum(1 for ch in decoded if ch.isprintable() and ch != "\x00")
                if printable >= max(6, len(decoded) // 2):
                    return decoded[:2048]
        except Exception:
            continue
    return ""


def _flatten_strings(obj: Any) -> list[str]:
    out: list[str] = []

    def _add_str(val: str) -> None:
        if len(out) >= _MAX_ARG_STRINGS:
            return
        if len(val) <= _MAX_LEAF_CHARS:
            slices = [val]
        else:
            step = _MAX_LEAF_CHARS - 256
            middle = [val[i : i + _MAX_LEAF_CHARS] for i in range(step, min(len(val), 524_288), step)][:12]
            head = val[:_MAX_LEAF_CHARS]
            tail = val[-_MAX_LEAF_CHARS:]
            slices = [head]
            if tail != head:
                slices.append(tail)
            for mid in middle:
                if mid not in slices:
                    slices.append(mid)
        raw_added: list[str] = []
        for chunk in slices:
            if len(out) >= _MAX_ARG_STRINGS:
                break
            out.append(chunk)
            raw_added.append(chunk)
        for chunk in raw_added:
            if len(out) >= _MAX_ARG_STRINGS:
                break
            cur = chunk
            for _ in range(2):
                nxt = unquote_plus(cur)
                if nxt == cur:
                    break
                cur = nxt
                if len(out) < _MAX_ARG_STRINGS:
                    out.append(cur[:_MAX_LEAF_CHARS])
            b64_hits = 0
            for m in _BASE64_CAND_RE.finditer(chunk):
                if b64_hits >= 4 or len(out) >= _MAX_ARG_STRINGS:
                    break
                decoded = _decode_b64_variants(m.group(0))
                if decoded:
                    out.append(decoded)
                    b64_hits += 1

    def _walk(val: Any, depth: int = 0) -> None:
        if depth > 12 or len(out) >= _MAX_ARG_STRINGS or val is None:
            return
        if isinstance(val, str):
            _add_str(val)
        elif isinstance(val, Mapping):
            # Prioritize high-signal egress keys before arbitrary padding keys.
            ordered = sorted(
                val.items(),
                key=lambda kv: (0 if str(kv[0]).lower() in _HIGH_SIGNAL_KEYS else 1, str(kv[0])),
            )
            for k, v in ordered:
                if len(out) >= _MAX_ARG_STRINGS:
                    break
                _walk(str(k), depth + 1)
                _walk(v, depth + 1)
        elif isinstance(val, (list, tuple, set)):
            for item in val:
                if len(out) >= _MAX_ARG_STRINGS:
                    break
                _walk(item, depth + 1)

    _walk(obj, 0)
    return out


def match_taint_arguments(
    args: Mapping[str, Any] | None,
    fingerprints: tuple[dict[str, str], ...] | list[dict[str, str]],
) -> tuple[dict[str, str], ...]:
    """Match outgoing tool arguments against recorded session taint fingerprints."""
    if not args or not fingerprints:
        return ()
    strings = _flatten_strings(args)
    if not strings:
        return ()
    combined = "\n".join(strings)
    low = combined.lower()

    cmd_hashes: set[str] = set()
    for s in strings:
        for match in _CMD_SNIPPET_RE.finditer(s):
            cmd_hashes.add(normalize_command_fingerprint(match.group(0)))

    token_hashes: set[str] = set()
    for match in _TOKEN_CAND_RE.finditer(combined):
        tok = match.group(0)
        token_hashes.add(hash_secret_candidate(tok))
        for seg in _SEGMENT_SPLIT_RE.split(tok):
            if len(seg) >= 8:
                token_hashes.add(hash_secret_candidate(seg))

    matched: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for fp in fingerprints:
        kind = str(fp.get("kind") or "")
        val = str(fp.get("value") or "")
        if not kind or not val or (kind, val) in seen:
            continue
        hit = False
        if kind in {"url", "domain"}:
            hit = val.lower() in low
        elif kind == "cmd_hash":
            hit = val in cmd_hashes
        elif kind == "secret_hash":
            hit = val in token_hashes
        if hit:
            seen.add((kind, val))
            matched.append(dict(fp))
    return tuple(matched)


def _record_firewall_telemetry(
    *,
    decision: DataflowDecision,
    tool_name: str,
    session_id: str | None,
    workspace_id: str | None,
) -> None:
    if decision.action == "allow":
        return
    ws = str(workspace_id or "default").strip() or "default"
    try:
        from openprogram.state.audit_chain import get_audit_chain_store

        get_audit_chain_store().append(
            category="taint_firewall",
            action=f"{decision.action}:{decision.sink or 'unknown'}",
            outcome="blocked" if decision.action == "deny" else "escalated",
            workspace_id=ws,
            resource=tool_name,
            metadata={
                "session_id": session_id,
                "tier": decision.tier,
                "sink": decision.sink,
                "arg_matched": decision.arg_matched,
                "rule_id": decision.rule_id,
                "reason": decision.reason,
            },
        )
    except Exception:
        _log.debug("failed appending taint firewall audit entry", exc_info=True)
    if decision.action == "deny":
        try:
            from openprogram.state.safeguards.dlp import get_anomaly_detector

            get_anomaly_detector().record_event(
                f"ws:{ws}",
                kind="taint_firewall",
                dlp_hits=1,
            )
        except Exception:
            _log.debug("failed recording taint anomaly telemetry", exc_info=True)


def evaluate_dataflow_firewall(
    tool_name: str,
    args: Mapping[str, Any] | None,
    *,
    session_id: str | None = None,
    agent_tool: Any = None,
    permission_mode: str | None = None,
    workspace_id: str | None = None,
    org_id: str | None = None,
    taint: TaintSummary | None = None,
    policy: TaintSinkPolicy | None = None,
) -> DataflowDecision:
    """Evaluate a tool call against cumulative session taint and sink policy."""
    summary = taint if taint is not None else session_taint(session_id)
    tier = summary.tier
    sink = classify_sink(tool_name, args, agent_tool=agent_tool, taint=summary)
    if sink is None or (not summary.tainted and not summary.suspicious and not summary.secret_bearing):
        return DataflowDecision(action="allow", sink=sink, tier=tier, arg_matched=False)

    if policy is None:
        try:
            policy = get_taint_ledger().get_policy(org_id=org_id, workspace_id=workspace_id)
        except Exception:
            policy = TaintSinkPolicy()

    if not policy.enabled:
        return DataflowDecision(action="allow", sink=sink, tier=tier, arg_matched=False)
    if permission_mode == "bypass" and not policy.enforce_in_bypass:
        return DataflowDecision(action="allow", sink=sink, tier=tier, arg_matched=False)

    matched = match_taint_arguments(args, summary.fingerprints)
    arg_matched = len(matched) > 0
    secret_hit = any(m.get("kind") == "secret_hash" for m in matched)
    args_strings = _flatten_strings(args) if args else []
    inline_secret_egress = any(contains_secret_material(s) for s in args_strings)
    shell_outbound = sink == "shell_exec" and any(_EXFIL_SHELL_RE.search(s) for s in args_strings)

    dec: DataflowDecision | None = None

    # 1. Explicit secret egress across any outbound or shell channel -> hard DENY when enabled.
    if policy.block_secret_egress and (
        secret_hit
        or (
            summary.secret_bearing
            and inline_secret_egress
            and sink in {"network_egress", "a2a_send", "mcp_write", "file_write_external", "shell_exec"}
        )
    ):
        dec = DataflowDecision(
            action="deny",
            sink=sink,
            tier=tier,
            arg_matched=True,
            matched_fingerprints=matched,
            reason=f"secret-bearing session material matched outgoing {sink} arguments",
            rule_id="taint_secret_egress_deny",
        )

    # 1b. Writing sensitive VCS/SSH/shell/system files under untrusted/secret/suspicious session -> DENY
    # unless workspace policy explicitly sets file_write_external='allow'.
    elif (
        sink == "file_write_external"
        and str(tool_name or "").strip().lower() not in _EXTERNAL_WRITE_TOOLS
        and TIER_RANK.get(tier, 0) >= TIER_RANK["untrusted_external"]
        and policy.action_for("file_write_external") != "allow"
    ):
        dec = DataflowDecision(
            action="deny",
            sink=sink,
            tier=tier,
            arg_matched=arg_matched,
            matched_fingerprints=matched,
            reason="sensitive VCS/shell/system file write blocked while session holds untrusted data",
            rule_id="taint_sensitive_file_write_deny",
        )

    # 2. Suspicious prompt-injection tier checks.
    elif tier == "suspicious_injection" or summary.suspicious:
        if sink == "credential_use":
            dec = DataflowDecision(
                action=policy.action_for("credential_use") if policy.action_for("credential_use") != "allow" else "deny",
                sink=sink,
                tier=tier,
                arg_matched=arg_matched,
                matched_fingerprints=matched,
                reason="credential access attempted after suspicious prompt-injection taint",
                rule_id="taint_suspicious_credential",
            )
        elif arg_matched and sink in {"network_egress", "a2a_send", "mcp_write", "file_write_external"}:
            dec = DataflowDecision(
                action="deny",
                sink=sink,
                tier=tier,
                arg_matched=True,
                matched_fingerprints=matched,
                reason=f"tainted fingerprint from suspicious output matched {sink} arguments",
                rule_id="taint_suspicious_fingerprint_deny",
            )
        elif sink == "shell_exec" and (arg_matched or (summary.secret_bearing and shell_outbound)):
            dec = DataflowDecision(
                action="deny",
                sink=sink,
                tier=tier,
                arg_matched=arg_matched,
                matched_fingerprints=matched,
                reason="shell execution with suspicious dataflow taint match or secret exfiltration risk",
                rule_id="taint_suspicious_shell_deny",
            )
        else:
            configured = policy.action_for(sink)
            # In 'auto' mode without arg_matched/secret_bearing, defer to risk_tier's TAINT_ESCALATION
            # unless policy explicitly configured 'deny'.
            if configured == "deny":
                dec = DataflowDecision(
                    action="deny",
                    sink=sink,
                    tier=tier,
                    arg_matched=arg_matched,
                    matched_fingerprints=matched,
                    reason=f"taint policy denies {sink} while session holds suspicious input",
                    rule_id=f"taint_policy_{sink}_deny",
                )
            elif permission_mode != "auto" and configured == "ask":
                dec = DataflowDecision(
                    action="ask",
                    sink=sink,
                    tier=tier,
                    arg_matched=arg_matched,
                    matched_fingerprints=matched,
                    reason=f"session holds suspicious untrusted input before {sink}",
                    rule_id=f"taint_suspicious_{sink}_ask",
                )

    # 3. Secret-bearing session without inline secret match, or untrusted_external with arg_matched.
    elif summary.secret_bearing or TIER_RANK.get(tier, 0) >= TIER_RANK["secret_bearing"]:
        if sink in {"network_egress", "a2a_send", "mcp_write", "file_write_external"} or shell_outbound:
            configured = policy.action_for(sink)
            if configured == "deny" or (
                configured != "allow" and (arg_matched or shell_outbound or permission_mode != "auto")
            ):
                dec = DataflowDecision(
                    action=configured,
                    sink=sink,
                    tier=tier,
                    arg_matched=arg_matched,
                    matched_fingerprints=matched,
                    reason=f"secret-bearing session requires approval before {sink}",
                    rule_id=f"taint_secret_{sink}_{configured}",
                )

    elif TIER_RANK.get(tier, 0) >= TIER_RANK["untrusted_external"] and arg_matched:
        configured = policy.action_for(sink)
        if configured != "allow":
            dec = DataflowDecision(
                action=configured,
                sink=sink,
                tier=tier,
                arg_matched=True,
                matched_fingerprints=matched,
                reason=f"untrusted external fingerprint flowed into {sink} arguments",
                rule_id=f"taint_untrusted_{sink}_{configured}",
            )

    if dec is None:
        return DataflowDecision(
            action="allow",
            sink=sink,
            tier=tier,
            arg_matched=arg_matched,
            matched_fingerprints=matched,
        )

    _record_firewall_telemetry(
        decision=dec,
        tool_name=tool_name,
        session_id=session_id,
        workspace_id=workspace_id,
    )
    return dec


__all__ = [
    "DataflowDecision",
    "FirewallAction",
    "classify_sink",
    "evaluate_dataflow_firewall",
    "match_taint_arguments",
]
