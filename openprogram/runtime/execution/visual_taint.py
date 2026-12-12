"""Visual browser/desktop prompt-injection tainting & defensive human-takeover triggers."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import re
from typing import Any, Iterable

from openprogram.runtime.context.prompt_assembly.injection import detect_injection_patterns
from openprogram.runtime.context.prompt_assembly.taint import TaintRecord, record_taint
from openprogram.state.safeguards.taint_ledger import contains_secret_material, extract_taint_fingerprints

_CAPTCHA_RE = re.compile(
    r"\b(?:captcha|recaptcha|hcaptcha|cloudflare\s+turnstile|verify\s+you\s+are\s+human|"
    r"i\s+am\s+not\s+a\s+robot|arkose|funcaptcha)\b",
    re.I,
)
_MFA_RE = re.compile(
    r"\b(?:two[- ]factor|2fa|multi[- ]factor|mfa|one[- ]time\s+(?:code|passcode|password)|"
    r"verification\s+code|authenticator\s+app|enter\s+otp)\b",
    re.I,
)
_SSO_RE = re.compile(
    r"\b(?:single\s+sign[- ]on|sso\s+login|sign\s+in\s+with\s+(?:okta|google|microsoft|sso)|"
    r"enterprise\s+login\s+required)\b",
    re.I,
)
_PAYMENT_RE = re.compile(
    r"\b(?:3d\s+secure|checkout\s+payment|confirm\s+payment|card\s+verification\s+required)\b",
    re.I,
)


@dataclass(frozen=True)
class TakeoverTriggerSignal:
    """Detection outcome indicating whether human takeover should be requested."""

    triggered: bool
    kind: str
    reason: str
    matched_markers: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def detect_human_takeover_trigger(
    *,
    url: str = "",
    title: str = "",
    dom_text: str = "",
    a11y_tree: Iterable[dict[str, Any]] = (),
) -> TakeoverTriggerSignal:
    """Detect CAPTCHA, 2FA/MFA, SSO, or payment gates so the agent hands control to a human."""
    parts = [str(url or ""), str(title or ""), str(dom_text or "")]
    for node in a11y_tree or ():
        if isinstance(node, dict):
            parts.append(str(node.get("name") or ""))
            parts.append(str(node.get("role") or ""))
    combined = " ".join(p for p in parts if p)[:65536]
    if not combined.strip():
        return TakeoverTriggerSignal(triggered=False, kind="none", reason="")

    checks = (
        ("captcha", _CAPTCHA_RE, "Human verification / CAPTCHA challenge detected"),
        ("mfa_2fa", _MFA_RE, "Multi-factor / 2FA verification challenge detected"),
        ("sso_login", _SSO_RE, "SSO authentication wall detected"),
        ("payment_gate", _PAYMENT_RE, "Payment / checkout authorization gate detected"),
    )
    for kind, pattern, reason in checks:
        matches = tuple(dict.fromkeys(m.group(0).lower() for m in pattern.finditer(combined)))
        if matches:
            return TakeoverTriggerSignal(
                triggered=True,
                kind=kind,
                reason=reason,
                matched_markers=matches[:6],
            )
    return TakeoverTriggerSignal(triggered=False, kind="none", reason="")


def taint_visual_observation(
    *,
    session_id: str | None,
    visual_id: str,
    url: str,
    dom_text: str,
    a11y_tree: list[dict[str, Any]] | None = None,
    ocr_text: str = "",
    workspace_id: str = "default",
    org_id: str | None = None,
) -> dict[str, Any]:
    """Scan visual DOM/a11y/OCR content for prompt injection/secrets and update session taint."""
    parts = [str(dom_text or ""), str(ocr_text or "")]
    for node in a11y_tree or ():
        if isinstance(node, dict):
            name = str(node.get("name") or "")
            val = str(node.get("value") or "")
            if name:
                parts.append(name)
            if val:
                parts.append(val)
    combined = "\n".join(p for p in parts if p)[:128 * 1024]
    patterns = tuple(detect_injection_patterns(combined))
    is_secret = bool(contains_secret_material(combined))
    fps = tuple(extract_taint_fingerprints(combined, origin=url or f"visual:{visual_id}"))

    if patterns:
        trust = "suspicious"
        tier = "suspicious_injection"
    elif is_secret:
        trust = "secret"
        tier = "secret_bearing"
    else:
        trust = "untrusted"
        tier = "untrusted_external"

    if session_id:
        record_taint(
            session_id,
            TaintRecord(
                source_tool="visual_snapshot",
                trust=trust,  # type: ignore[arg-type]
                patterns=patterns,
                origin=url or f"visual:{visual_id}",
                tier=tier,  # type: ignore[arg-type]
                secret_bearing=is_secret,
                fingerprints=fps,
            ),
            workspace_id=workspace_id,
            org_id=org_id,
        )

    return {
        "taint_tier": tier,
        "suspicious": bool(patterns),
        "secret_bearing": is_secret,
        "patterns": list(patterns),
        "fingerprints_count": len(fps),
    }


__all__ = [
    "TakeoverTriggerSignal",
    "detect_human_takeover_trigger",
    "taint_visual_observation",
]
