"""Deterministic 4-tier risk scoring and taint-aware escalation for Auto permission mode."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

from openprogram.runtime.permissions import command_acts, tool_profiles
from openprogram.runtime.security.taint import TaintSummary, is_mcp_tool, resolve_mcp_tool
from openprogram.runtime.permissions.auto_mode.classifier import safe_call

RiskTier = Literal["low", "medium", "high", "critical"]
EscalationAction = Literal["none", "classify", "ask"]

_SHELL_TOOLS = frozenset({"bash"})
_MUTATING_TOOLS = frozenset({"bash", "write", "edit", "apply_patch"})

# A plain curl or wget is an ordinary command: Sandbox decides whether it reaches
# the network, as Codex's does. Piped into a shell it is critical (``command_acts``), and
# after suspicious input an upload asks (``_UPLOAD_CMD_RE``).

_EXFIL_CMD_RE = re.compile(
    r"\b(?:curl|wget|nc|ncat|scp|ssh|sftp|rsync|irm|iwr|invoke-restmethod|invoke-webrequest|start-bitstransfer)\b|"
    r"net\.(?:webclient|http|sockets)\b|python[0-9.]*\s+-c[^\n]*(?:urllib|requests|httpx|socket)",
    re.I,
)

#: Of those, what sends something out (a body, a file, a remote shell): asked about
#: after suspicious input, where a plain fetch is reviewed.
_UPLOAD_CMD_RE = re.compile(
    r"\b(?:nc|ncat|scp|ssh|sftp|rsync)\b|"
    r"\bcurl\b[^\n;|&]*\s(?:-d\b|--data\S*|-F\b|--form\S*|-T\b|--upload-file\b|"
    r"(?:-X|--request)\s*(?:POST|PUT|PATCH|DELETE)\b)|"
    r"\bwget\b[^\n;|&]*--(?:post|body)-\S+|"
    r"\b(?:irm|iwr|invoke-restmethod|invoke-webrequest|curl|wget)\b[^\n;|&]*\s-(?:body|infile|form|me\w*[\s:]+['\"]?(?:POST|PUT|PATCH|DELETE)\b)|"
    r"\bstart-bitstransfer\b[^\n;|&]*\bupload|\.upload(?:string|data|file|values)\b|\bsend-mailmessage\b|"
    r"requests\.(?:post|put|patch)\b|httpx\.(?:post|put|patch)\b|method\s*=\s*['\"](?:POST|PUT|PATCH)['\"]|"
    r"\bdata\s*=|(?:^|[\s\\/'\"@])\.env\b|id_rsa|\.ssh[\\/]|\.aws[\\/]",
    re.I,
)


@dataclass(frozen=True)
class RiskAssessment:
    tier: RiskTier
    reasons: tuple[str, ...] = ()
    tainted: bool = False
    escalation: EscalationAction = "classify"
    fast_allow: bool = False


def _mcp_annotations(agent_tool: Any) -> Any:
    if agent_tool is None:
        return None
    return getattr(agent_tool, "_mcp_annotations", None) or getattr(agent_tool, "annotations", None)


def _annotation_flag(annotations: Any, key: str) -> Any:
    if annotations is None:
        return None
    if isinstance(annotations, dict):
        return annotations.get(key)
    return getattr(annotations, key, None)


def _resolve_tool(tool_name: str, agent_tool: Any) -> Any:
    if agent_tool is not None:
        return agent_tool
    clean = str(tool_name or "").strip()
    if not clean:
        return None
    for candidate in tool_profiles.dispatch_tools() or ():
        if getattr(candidate, "name", None) == clean:
            return candidate
    return resolve_mcp_tool(clean, None)


def assess_tool_risk(
    tool_name: str,
    args: dict[str, Any] | None = None,
    *,
    agent_tool: Any = None,
    req: Any = None,
    taint: TaintSummary | None = None,
) -> RiskAssessment:
    """Classify a tool call deterministically into low/medium/high/critical tiers."""
    del req  # reserved for mode/workspace refinements without changing caller signature
    name = (tool_name or "").lower()
    args_dict = args if isinstance(args, dict) else {}
    unwrapped = tool_profiles.unwrap_proxy(tool_name, args_dict)
    if unwrapped is not None:
        return assess_tool_risk(
            unwrapped[1],
            unwrapped[2],
            agent_tool=unwrapped[0],
            taint=taint,
        )
    suspicious_taint = bool(taint is not None and taint.suspicious)
    reasons: list[str] = []

    if name in _SHELL_TOOLS:
        cmd = str(args_dict.get("command") or "")
        danger, dangers = command_acts.rate(cmd) or ("", ())
        if danger == "critical":
            return RiskAssessment(
                tier="critical",
                reasons=dangers,
                tainted=suspicious_taint,
                escalation="ask",
                fast_allow=False,
            )
        if suspicious_taint and _UPLOAD_CMD_RE.search(cmd):
            reasons.append("outbound upload shell command while session holds suspicious untrusted input")
            return RiskAssessment(
                tier="critical",
                reasons=tuple(reasons),
                tainted=True,
                escalation="ask",
                fast_allow=False,
            )
        if suspicious_taint and _EXFIL_CMD_RE.search(cmd):
            # A command that only fetches is reviewed with the taint in front of the
            # reviewer, not put to the person: after one suspicious page every curl
            # or script that reads the web would ask.
            reasons.append("outbound network shell command while session holds suspicious untrusted input")
            return RiskAssessment(
                tier="high",
                reasons=tuple(reasons),
                tainted=True,
                escalation="classify",
                fast_allow=False,
            )
        reasons += dangers
        if suspicious_taint:
            reasons.append("shell execution after suspicious untrusted input")
        if reasons:
            return RiskAssessment(
                tier="high",
                reasons=tuple(reasons),
                tainted=suspicious_taint,
                escalation="classify",
                fast_allow=False,
            )
        return RiskAssessment(
            tier="medium",
            reasons=("standard shell command",),
            tainted=False,
            escalation="classify",
            fast_allow=False,
        )

    later = tool_profiles.later_call(tool_name, args_dict)
    if later is not None:
        # The danger of the call it amounts to is its own; that such a call is harmless says nothing.
        rated = assess_tool_risk(*later, taint=taint)
        if rated.tier in ("high", "critical"):
            return rated

    eff_tool = _resolve_tool(tool_name, agent_tool)
    sends = bool(getattr(eff_tool, "_sends_on_behalf", False))
    annotations = _mcp_annotations(eff_tool)
    readonly_hint = _annotation_flag(annotations, "readOnlyHint") is True
    destructive_hint = _annotation_flag(annotations, "destructiveHint") is True

    if sends and suspicious_taint:
        return RiskAssessment(
            tier="critical",
            reasons=("outbound send-on-behalf tool after suspicious untrusted input",),
            tainted=True,
            escalation="ask",
            fast_allow=False,
        )

    found = tool_profiles.profile(tool_name)
    danger = found.danger(args_dict) if found is not None and found.danger is not None else None
    if danger or destructive_hint or sends:
        if danger:
            reasons.append(danger)
        if destructive_hint:
            reasons.append("MCP tool marked destructiveHint")
        if sends:
            reasons.append("outbound communication capability")
        return RiskAssessment(
            tier="high",
            reasons=tuple(reasons),
            tainted=suspicious_taint,
            escalation="classify",
            fast_allow=False,
        )

    if safe_call(tool_name, args_dict):
        return RiskAssessment(
            tier="low",
            reasons=("read-only / allowlisted tool",),
            tainted=False,
            escalation="none",
            fast_allow=True,
        )

    if is_mcp_tool(tool_name, eff_tool) and readonly_hint and not destructive_hint and not sends:
        if suspicious_taint:
            return RiskAssessment(
                tier="medium",
                reasons=("read-only MCP call under suspicious taint requires classification",),
                tainted=True,
                escalation="classify",
                fast_allow=False,
            )
        return RiskAssessment(
            tier="low",
            reasons=("MCP readOnlyHint=true without destructive/outbound hints",),
            tainted=False,
            escalation="none",
            fast_allow=True,
        )

    if name in _MUTATING_TOOLS or any(k in name for k in ("write", "edit", "apply_patch")):
        if suspicious_taint:
            return RiskAssessment(
                tier="high",
                reasons=("mutating edit while session holds suspicious untrusted input",),
                tainted=True,
                escalation="classify",
                fast_allow=False,
            )
        return RiskAssessment(
            tier="medium",
            reasons=("file mutation tool",),
            tainted=False,
            escalation="classify",
            fast_allow=False,
        )

    return RiskAssessment(
        tier="high" if suspicious_taint else "medium",
        reasons=("tool call under suspicious taint" if suspicious_taint else "unclassified tool call",),
        tainted=suspicious_taint,
        escalation="classify",
        fast_allow=False,
    )


def card_level(tool_name: str, args: dict[str, Any], *, agent_tool: Any = None) -> str:
    """The danger an approval card shows: ``low``, ``medium`` or ``high``."""
    tier = assess_tool_risk(tool_name, args, agent_tool=agent_tool).tier
    return "high" if tier == "critical" else tier


__all__ = ["EscalationAction", "RiskAssessment", "RiskTier", "assess_tool_risk", "card_level"]
