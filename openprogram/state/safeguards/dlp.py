"""Inline Data Loss Prevention (DLP) policy engine and behavioral anomaly detection."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Literal, Mapping

from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

from openprogram.state.secrets.removal import (
    _CARD_RE,
    _EMAIL_RE,
    _IPV4_RE,
    _JWT_RE,
    _PHONE_RE,
    _SSN_RE,
    SECRET_ASSIGNMENT_PATTERNS,
    SECRET_PATTERNS,
    PIIRedactionPolicy,
    PIIRedactor,
    _luhn_valid,
    remove_secrets,
)

_log = logging.getLogger(__name__)

DLPMode = Literal["off", "audit", "redact", "block"]
_VALID_MODES = frozenset({"off", "audit", "redact", "block"})
_DLP_MODE_ENV = "OPENPROGRAM_DLP_MODE"
MAX_CUSTOM_PATTERNS = 32
MAX_CUSTOM_PATTERN_LEN = 256
_NESTED_QUANTIFIER_RE = re.compile(
    r"\((?:[^()\\]|\\.)*(?:[+*]|\{\d+,\s*\d*\})(?:[^()\\]|\\.)*\)\s*(?:[+*?]|\{\d+)"
)

_DLP_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create dlp_policies table for distributed/persistent tenant DLP configuration",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS dlp_policies ("
            "scope_key TEXT PRIMARY KEY, "
            "scope_type TEXT NOT NULL, "
            "scope_id TEXT NOT NULL, "
            "policy_json TEXT NOT NULL, "
            "updated_at REAL NOT NULL);"
            "CREATE INDEX IF NOT EXISTS idx_dlp_policies_scope ON dlp_policies(scope_type, scope_id);"
        ),
    ),
    SchemaMigration(
        version=2,
        description="create dlp_anomaly_alerts table for shared cross-worker anomaly visibility",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS dlp_anomaly_alerts ("
            "alert_id TEXT PRIMARY KEY, "
            "actor_key TEXT NOT NULL, "
            "kind TEXT NOT NULL, "
            "value REAL NOT NULL, "
            "threshold REAL NOT NULL, "
            "window_seconds REAL NOT NULL, "
            "ts REAL NOT NULL, "
            "detail TEXT NOT NULL DEFAULT '');"
            "CREATE INDEX IF NOT EXISTS idx_dlp_anomaly_actor_ts ON dlp_anomaly_alerts(actor_key, ts DESC);"
        ),
    ),
)


@dataclass(frozen=True)
class DLPPolicy:
    """Tenant/workspace inline DLP policy for prompts, tool outputs, and responses."""

    enabled: bool = True
    mode: DLPMode = "redact"
    pii_policy: PIIRedactionPolicy = field(
        default_factory=lambda: PIIRedactionPolicy(redact_ipv4=False)
    )
    custom_patterns: tuple[tuple[str, str], ...] = ()
    exempt_tools: tuple[str, ...] = ()
    redaction_marker: str = "[DLP REDACTED]"

    def __post_init__(self) -> None:
        if self.mode not in _VALID_MODES:
            raise ValueError(f"unsupported DLP mode: {self.mode!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": bool(self.enabled),
            "mode": str(self.mode),
            "pii_policy": {
                "redact_emails": bool(self.pii_policy.redact_emails),
                "redact_phones": bool(self.pii_policy.redact_phones),
                "redact_ssn": bool(self.pii_policy.redact_ssn),
                "redact_credit_cards": bool(self.pii_policy.redact_credit_cards),
                "redact_ipv4": bool(self.pii_policy.redact_ipv4),
                "redact_jwts": bool(self.pii_policy.redact_jwts),
                "redact_secrets": bool(self.pii_policy.redact_secrets),
            },
            "custom_patterns": [[str(lbl), str(rx)] for lbl, rx in self.custom_patterns],
            "exempt_tools": list(self.exempt_tools),
            "redaction_marker": str(self.redaction_marker),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "DLPPolicy":
        raw_pii = data.get("pii_policy") if isinstance(data.get("pii_policy"), Mapping) else {}
        pii = PIIRedactionPolicy(
            redact_emails=bool(raw_pii.get("redact_emails", True)),
            redact_phones=bool(raw_pii.get("redact_phones", True)),
            redact_ssn=bool(raw_pii.get("redact_ssn", True)),
            redact_credit_cards=bool(raw_pii.get("redact_credit_cards", True)),
            redact_ipv4=bool(raw_pii.get("redact_ipv4", False)),
            redact_jwts=bool(raw_pii.get("redact_jwts", True)),
            redact_secrets=bool(raw_pii.get("redact_secrets", True)),
        )
        raw_custom = data.get("custom_patterns") or ()
        if len(list(raw_custom)) > MAX_CUSTOM_PATTERNS:
            raise ValueError(f"at most {MAX_CUSTOM_PATTERNS} custom DLP patterns are allowed")
        custom: list[tuple[str, str]] = []
        for entry in raw_custom:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                lbl, rx = str(entry[0]).strip(), str(entry[1])
                if lbl and rx:
                    if len(rx) > MAX_CUSTOM_PATTERN_LEN:
                        raise ValueError(
                            f"custom DLP pattern {lbl!r} exceeds maximum length {MAX_CUSTOM_PATTERN_LEN}"
                        )
                    if _NESTED_QUANTIFIER_RE.search(rx):
                        raise ValueError(
                            f"custom DLP pattern {lbl!r} rejected due to unsafe nested quantifiers"
                        )
                    re.compile(rx)  # validate eagerly
                    custom.append((lbl, rx))
        exempt = tuple(str(t).strip() for t in (data.get("exempt_tools") or ()) if str(t).strip())
        mode = str(data.get("mode") or "redact").strip().lower()
        return cls(
            enabled=bool(data.get("enabled", True)),
            mode=mode,  # type: ignore[arg-type]
            pii_policy=pii,
            custom_patterns=tuple(custom),
            exempt_tools=exempt,
            redaction_marker=str(data.get("redaction_marker") or "[DLP REDACTED]"),
        )


@dataclass(frozen=True)
class DLPDecision:
    """Outcome of inspecting a piece of text against a :class:`DLPPolicy`."""

    action: Literal["allow", "audit", "redact", "block"]
    matched: bool
    findings: tuple[str, ...]
    sanitized_text: str
    blocked: bool
    reason: str = ""


def _compile_custom(patterns: tuple[tuple[str, str], ...]) -> list[tuple[str, re.Pattern[str]]]:
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for label, regex in patterns:
        if label and regex:
            compiled.append((str(label), re.compile(str(regex))))
    return compiled


def _detect_findings(
    text: str,
    pol: PIIRedactionPolicy,
    custom_compiled: list[tuple[str, re.Pattern[str]]],
) -> list[str]:
    findings: list[str] = []
    if pol.redact_jwts and _JWT_RE.search(text):
        findings.append("jwt")
    if pol.redact_secrets and (
        any(p.search(text) for p in SECRET_PATTERNS)
        or any(p.search(text) for p in SECRET_ASSIGNMENT_PATTERNS)
        or remove_secrets(text) != text
    ):
        findings.append("secret")
    if pol.redact_emails and _EMAIL_RE.search(text):
        findings.append("email")
    if pol.redact_ssn and _SSN_RE.search(text):
        findings.append("ssn")
    if pol.redact_credit_cards:
        for match in _CARD_RE.finditer(text):
            if _luhn_valid(re.sub(r"\D", "", match.group(0))):
                findings.append("credit_card")
                break
    if pol.redact_phones and _PHONE_RE.search(text):
        findings.append("phone")
    if pol.redact_ipv4 and _IPV4_RE.search(text):
        findings.append("ipv4")
    for label, pattern in custom_compiled:
        if pattern.search(text):
            findings.append(f"custom:{label}")
    return findings


def _emit_dlp_audit_event(
    *,
    direction: str,
    tool_name: str | None,
    org_id: str | None,
    workspace_id: str | None,
    action: str,
    findings: tuple[str, ...],
) -> None:
    try:
        from openprogram.state.audit_chain import get_audit_chain_store

        get_audit_chain_store().append(
            category="dlp",
            action=f"dlp.{action}",
            actor_principal=str(org_id or workspace_id or "runtime"),
            workspace_id=workspace_id,
            resource=str(tool_name or direction),
            outcome=action,
            metadata={
                "direction": direction,
                "tool_name": tool_name,
                "org_id": org_id,
                "workspace_id": workspace_id,
                "findings": list(findings),
            },
        )
    except Exception:
        _log.debug("dlp audit record skipped", exc_info=True)


class DLPPolicyEngine:
    """Thread-safe inline DLP inspector with persistent global, org, and workspace policy tiers."""

    def __init__(
        self,
        default_policy: DLPPolicy | None = None,
        *,
        db_path: Path | str | None = None,
        store: RelationalStore | None = None,
        persist: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        if default_policy is None:
            env_mode = os.environ.get(_DLP_MODE_ENV, "").strip().lower()
            if env_mode in _VALID_MODES and env_mode != "off":
                self._env_default_policy = DLPPolicy(enabled=True, mode=env_mode)  # type: ignore[arg-type]
            else:
                self._env_default_policy = DLPPolicy(enabled=False, mode="off")
        else:
            self._env_default_policy = default_policy
        self._default_policy = self._env_default_policy
        self._org_policies: dict[str, DLPPolicy] = {}
        self._workspace_policies: dict[str, DLPPolicy] = {}
        self._compiled_cache: dict[tuple[tuple[str, str], ...], list[tuple[str, re.Pattern[str]]]] = {}
        self._store: RelationalStore | None = None
        self._store_fingerprint: tuple[int, float] | None = None
        if store is not None or db_path is not None or persist:
            from openprogram.state.paths import get_state_dir

            resolved = (
                Path(db_path)
                if db_path is not None
                else (get_state_dir() / "audit" / "dlp_policies.sqlite")
            )
            self._store = store or open_relational_store("dlp_policies", resolved)
            self._store.apply_migrations("dlp_policies", _DLP_MIGRATIONS)
            self.reload()

    def _scope_meta(
        self,
        *,
        org_id: str | None = None,
        workspace_id: str | None = None,
    ) -> tuple[str, str, str]:
        if workspace_id:
            return f"workspace:{workspace_id}", "workspace", str(workspace_id)
        if org_id:
            return f"org:{org_id}", "org", str(org_id)
        return "global", "global", "default"

    def _read_store_fingerprint(self) -> tuple[int, float] | None:
        if self._store is None:
            return None
        row = self._store.fetchone(
            "SELECT COUNT(*) AS cnt, COALESCE(MAX(updated_at), 0.0) AS max_ts FROM dlp_policies"
        )
        if row is None:
            return (0, 0.0)
        return (int(row["cnt"] or 0), float(row["max_ts"] or 0.0))

    def reload(self) -> None:
        """Reload all persisted DLP policies from the configured relational store."""
        if self._store is None:
            return
        rows = self._store.fetchall("SELECT scope_key, scope_type, scope_id, policy_json, updated_at FROM dlp_policies")
        max_ts = 0.0
        with self._lock:
            self._default_policy = self._env_default_policy
            self._org_policies.clear()
            self._workspace_policies.clear()
            for r in rows:
                try:
                    max_ts = max(max_ts, float(r["updated_at"] or 0.0))
                except (TypeError, ValueError):
                    pass
                try:
                    pol = DLPPolicy.from_dict(json.loads(str(r["policy_json"] or "{}")))
                except Exception:
                    _log.warning("skipping invalid persisted DLP policy %s", r["scope_key"], exc_info=True)
                    continue
                stype = str(r["scope_type"] or "")
                sid = str(r["scope_id"] or "")
                if stype == "workspace" and sid:
                    self._workspace_policies[sid] = pol
                elif stype == "org" and sid:
                    self._org_policies[sid] = pol
                elif stype == "global":
                    self._default_policy = pol
            self._store_fingerprint = (len(rows), max_ts)

    def _sync_if_stale(self) -> None:
        if self._store is None:
            return
        try:
            fp = self._read_store_fingerprint()
        except Exception:
            return
        if fp is not None and fp != self._store_fingerprint:
            self.reload()

    def close(self) -> None:
        with self._lock:
            store = self._store
            self._store = None
        if store is not None:
            store.close()

    def set_policy(
        self,
        policy: DLPPolicy,
        *,
        org_id: str | None = None,
        workspace_id: str | None = None,
    ) -> None:
        scope_key, scope_type, scope_id = self._scope_meta(org_id=org_id, workspace_id=workspace_id)
        with self._lock:
            if self._store is not None:
                with self._store.transaction():
                    self._store.execute(
                        """
                        INSERT INTO dlp_policies (scope_key, scope_type, scope_id, policy_json, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(scope_key) DO UPDATE SET
                            policy_json = excluded.policy_json,
                            updated_at = excluded.updated_at
                        """,
                        (
                            scope_key,
                            scope_type,
                            scope_id,
                            json.dumps(policy.to_dict(), ensure_ascii=False),
                            time.time(),
                        ),
                    )
            if workspace_id:
                self._workspace_policies[workspace_id] = policy
            elif org_id:
                self._org_policies[org_id] = policy
            else:
                self._default_policy = policy
            if self._store is not None:
                self._store_fingerprint = self._read_store_fingerprint()

    def delete_policy(
        self,
        *,
        org_id: str | None = None,
        workspace_id: str | None = None,
    ) -> bool:
        scope_key, scope_type, scope_id = self._scope_meta(org_id=org_id, workspace_id=workspace_id)
        with self._lock:
            removed = False
            if self._store is not None:
                with self._store.transaction():
                    cur = self._store.execute(
                        "DELETE FROM dlp_policies WHERE scope_key = ?",
                        (scope_key,),
                    )
                    removed = int(cur.rowcount or 0) > 0
            if scope_type == "workspace":
                removed = (self._workspace_policies.pop(scope_id, None) is not None) or removed
            elif scope_type == "org":
                removed = (self._org_policies.pop(scope_id, None) is not None) or removed
            else:
                had_custom = self._default_policy != self._env_default_policy
                self._default_policy = self._env_default_policy
                removed = had_custom or removed
            if self._store is not None:
                self._store_fingerprint = self._read_store_fingerprint()
            return removed

    def list_policies(
        self,
        *,
        org_id: str | None = None,
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        if self._store is not None:
            self.reload()
        out: list[dict[str, Any]] = []
        with self._lock:
            if org_id is None and workspace_id is None:
                out.append({
                    "scope_type": "global",
                    "scope_id": "default",
                    "policy": self._default_policy.to_dict(),
                })
                for oid, pol in sorted(self._org_policies.items()):
                    out.append({"scope_type": "org", "scope_id": oid, "policy": pol.to_dict()})
                for wid, pol in sorted(self._workspace_policies.items()):
                    out.append({"scope_type": "workspace", "scope_id": wid, "policy": pol.to_dict()})
                return out
            if org_id and org_id in self._org_policies:
                out.append({"scope_type": "org", "scope_id": org_id, "policy": self._org_policies[org_id].to_dict()})
            if workspace_id and workspace_id in self._workspace_policies:
                out.append({"scope_type": "workspace", "scope_id": workspace_id, "policy": self._workspace_policies[workspace_id].to_dict()})
            return out

    def get_policy(
        self,
        *,
        org_id: str | None = None,
        workspace_id: str | None = None,
    ) -> DLPPolicy:
        self._sync_if_stale()
        with self._lock:
            if workspace_id and workspace_id in self._workspace_policies:
                return self._workspace_policies[workspace_id]
            if org_id and org_id in self._org_policies:
                return self._org_policies[org_id]
            return self._default_policy

    def is_active(
        self,
        *,
        org_id: str | None = None,
        workspace_id: str | None = None,
    ) -> bool:
        pol = self.get_policy(org_id=org_id, workspace_id=workspace_id)
        return bool(pol.enabled and pol.mode != "off")

    def inspect_text(
        self,
        text: str,
        *,
        direction: str = "tool_output",
        tool_name: str | None = None,
        org_id: str | None = None,
        workspace_id: str | None = None,
        record_audit: bool = False,
    ) -> DLPDecision:
        """Evaluate ``text`` against the applicable DLP policy and return a :class:`DLPDecision`."""
        if not text:
            return DLPDecision(
                action="allow",
                matched=False,
                findings=(),
                sanitized_text=text,
                blocked=False,
            )
        policy = self.get_policy(org_id=org_id, workspace_id=workspace_id)
        if not policy.enabled or policy.mode == "off":
            return DLPDecision(
                action="allow",
                matched=False,
                findings=(),
                sanitized_text=text,
                blocked=False,
            )
        if tool_name and tool_name in policy.exempt_tools:
            return DLPDecision(
                action="allow",
                matched=False,
                findings=(),
                sanitized_text=text,
                blocked=False,
            )
        with self._lock:
            custom_compiled = self._compiled_cache.get(policy.custom_patterns)
            if custom_compiled is None:
                if len(self._compiled_cache) >= 256:
                    oldest_key = next(iter(self._compiled_cache))
                    self._compiled_cache.pop(oldest_key, None)
                custom_compiled = _compile_custom(policy.custom_patterns)
                self._compiled_cache[policy.custom_patterns] = custom_compiled

        findings = _detect_findings(text, policy.pii_policy, custom_compiled)
        if not findings:
            return DLPDecision(
                action="allow",
                matched=False,
                findings=(),
                sanitized_text=text,
                blocked=False,
            )
        unique_findings = tuple(dict.fromkeys(findings))
        if policy.mode == "audit":
            if record_audit:
                _emit_dlp_audit_event(
                    direction=direction,
                    tool_name=tool_name,
                    org_id=org_id,
                    workspace_id=workspace_id,
                    action="audit",
                    findings=unique_findings,
                )
            return DLPDecision(
                action="audit",
                matched=True,
                findings=unique_findings,
                sanitized_text=text,
                blocked=False,
                reason=f"DLP audit detected: {', '.join(unique_findings)}",
            )
        if policy.mode == "redact":
            cleaned = PIIRedactor(policy.pii_policy).redact_text(text)
            for _label, pattern in custom_compiled:
                cleaned = pattern.sub(policy.redaction_marker, cleaned)
            if record_audit:
                _emit_dlp_audit_event(
                    direction=direction,
                    tool_name=tool_name,
                    org_id=org_id,
                    workspace_id=workspace_id,
                    action="redact",
                    findings=unique_findings,
                )
            return DLPDecision(
                action="redact",
                matched=True,
                findings=unique_findings,
                sanitized_text=cleaned,
                blocked=False,
                reason=f"DLP redacted: {', '.join(unique_findings)}",
            )
        if record_audit:
            _emit_dlp_audit_event(
                direction=direction,
                tool_name=tool_name,
                org_id=org_id,
                workspace_id=workspace_id,
                action="block",
                findings=unique_findings,
            )
        blocked_text = f"[blocked by DLP policy: {', '.join(unique_findings)}]"
        return DLPDecision(
            action="block",
            matched=True,
            findings=unique_findings,
            sanitized_text=blocked_text,
            blocked=True,
            reason=f"DLP blocked sensitive content: {', '.join(unique_findings)}",
        )


class StreamingDLPFilter:
    """Sliding-window holdback filter preventing split-chunk DLP bypasses across SSE deltas."""

    def __init__(
        self,
        engine: DLPPolicyEngine,
        *,
        direction: str = "response_egress",
        org_id: str | None = None,
        workspace_id: str | None = None,
        holdback_chars: int = 192,
    ) -> None:
        self._engine = engine
        self._direction = direction
        self._org_id = org_id
        self._workspace_id = workspace_id
        self._holdback = max(32, int(holdback_chars))
        self._buf = ""
        self._blocked: DLPDecision | None = None
        self._findings: list[str] = []

    @property
    def matched_findings(self) -> tuple[str, ...]:
        return tuple(dict.fromkeys(self._findings))

    def push(self, chunk: str) -> tuple[str, DLPDecision | None]:
        """Consume one text delta and return ``(safe_text_to_emit, terminal_block_decision)``."""
        if self._blocked is not None:
            return "", self._blocked
        if not chunk:
            return "", None
        pol = self._engine.get_policy(org_id=self._org_id, workspace_id=self._workspace_id)
        if not pol.enabled or pol.mode == "off":
            if self._buf:
                out = self._buf + chunk
                self._buf = ""
                return out, None
            return chunk, None

        self._buf += chunk
        if pol.mode == "block":
            dec = self._engine.inspect_text(
                self._buf,
                direction=self._direction,
                org_id=self._org_id,
                workspace_id=self._workspace_id,
                record_audit=False,
            )
            if dec.blocked:
                dec = self._engine.inspect_text(
                    self._buf,
                    direction=self._direction,
                    org_id=self._org_id,
                    workspace_id=self._workspace_id,
                    record_audit=True,
                )
                self._findings.extend(dec.findings)
                self._buf = ""
                self._blocked = dec
                return "", dec
            return "", None

        if len(self._buf) <= self._holdback:
            return "", None

        dec = self._engine.inspect_text(
            self._buf,
            direction=self._direction,
            org_id=self._org_id,
            workspace_id=self._workspace_id,
            record_audit=False,
        )
        if dec.matched:
            self._findings.extend(dec.findings)
        cleaned = dec.sanitized_text
        emit_len = max(0, len(cleaned) - self._holdback)
        emit_text = cleaned[:emit_len]
        self._buf = cleaned[emit_len:]
        return emit_text, None

    def finish(self) -> tuple[str, DLPDecision | None]:
        """Flush buffered tail once the stream completes, returning final safe text or block decision."""
        if self._blocked is not None:
            return "", self._blocked
        pol = self._engine.get_policy(org_id=self._org_id, workspace_id=self._workspace_id)
        if not pol.enabled or pol.mode == "off":
            out = self._buf
            self._buf = ""
            return out, None
        tail = self._buf
        self._buf = ""
        dec = self._engine.inspect_text(
            tail,
            direction=self._direction,
            org_id=self._org_id,
            workspace_id=self._workspace_id,
            record_audit=bool(tail),
        )
        if dec.matched:
            self._findings.extend(dec.findings)
        if dec.blocked:
            return "", dec
        if self._findings and not dec.matched:
            unique = tuple(dict.fromkeys(self._findings))
            _emit_dlp_audit_event(
                direction=self._direction,
                tool_name=None,
                org_id=self._org_id,
                workspace_id=self._workspace_id,
                action=pol.mode,
                findings=unique,
            )
            return dec.sanitized_text, DLPDecision(
                action=pol.mode,
                matched=True,
                findings=unique,
                sanitized_text=dec.sanitized_text,
                blocked=False,
                reason=f"DLP {pol.mode}: {', '.join(unique)}",
            )
        return dec.sanitized_text, dec


@dataclass(frozen=True)
class AnomalyAlert:
    """Alert emitted when an actor exceeds sliding-window safety/cost/exfiltration thresholds."""

    actor_key: str
    kind: Literal["request_burst", "cost_spike", "dlp_burst", "auth_failure_burst"]
    value: float
    threshold: float
    window_seconds: float
    timestamp: float
    detail: str


class AnomalyDetector:
    """Sliding-window behavioral detector for cost spikes, exfiltration bursts, and auth abuse."""

    def __init__(
        self,
        *,
        window_seconds: float = 60.0,
        max_requests_per_window: int = 120,
        max_cost_per_window_usd: float = 25.0,
        max_dlp_hits_per_window: int = 5,
        max_auth_failures_per_window: int = 10,
        clock: Callable[[], float] | None = None,
        max_alerts: int = 500,
        counter_adapter: Any | None = None,
        store: RelationalStore | None = None,
        db_path: Path | str | None = None,
        persist: bool = False,
    ) -> None:
        self._window_s = max(1.0, float(window_seconds))
        self._max_requests = max(1, int(max_requests_per_window))
        self._max_cost = max(0.01, float(max_cost_per_window_usd))
        self._max_dlp_hits = max(1, int(max_dlp_hits_per_window))
        self._max_auth_failures = max(1, int(max_auth_failures_per_window))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._events: dict[str, deque[tuple[float, float, int, int]]] = {}
        self._alerts: deque[AnomalyAlert] = deque(maxlen=max(10, int(max_alerts)))
        self._store: RelationalStore | None = None
        if store is not None or db_path is not None or persist:
            from openprogram.state.paths import get_state_dir

            resolved = (
                Path(db_path)
                if db_path is not None
                else (get_state_dir() / "audit" / "dlp_policies.sqlite")
            )
            self._store = store or open_relational_store("dlp_policies", resolved)
            self._store.apply_migrations("dlp_policies", _DLP_MIGRATIONS)
        if counter_adapter is not None:
            self._counter_adapter = counter_adapter
        else:
            self._counter_adapter = None
            try:
                from openprogram.state.backend_adapter import (
                    distributed_coordination_enabled,
                    get_state_backend_adapter,
                )

                if distributed_coordination_enabled():
                    self._counter_adapter = get_state_backend_adapter()
            except Exception:
                self._counter_adapter = None

    def close(self) -> None:
        with self._lock:
            store = self._store
            self._store = None
        if store is not None:
            store.close()

    def record_event(
        self,
        actor_key: str,
        *,
        kind: str = "tool_call",
        cost_usd: float = 0.0,
        dlp_hits: int = 0,
        auth_failed: bool = False,
    ) -> list[AnomalyAlert]:
        """Record one actor event and return any threshold breach alerts raised in the window."""
        clean_actor = str(actor_key or "anonymous").strip() or "anonymous"
        now = float(self._clock())
        cutoff = now - self._window_s
        auth_inc = 1 if auth_failed else 0
        dlp_inc = max(0, int(dlp_hits))
        cost_inc = max(0.0, float(cost_usd))

        raised: list[AnomalyAlert] = []
        adapter = self._counter_adapter
        if adapter is not None:
            req_count = int(adapter.incr_window(f"anom:req:{clean_actor}", 1, window_s=self._window_s))
            cost_micros = int(
                adapter.incr_window(
                    f"anom:cost_u:{clean_actor}",
                    int(round(cost_inc * 1_000_000)),
                    window_s=self._window_s,
                )
            )
            total_cost = float(cost_micros) / 1_000_000.0
            total_dlp = int(
                adapter.incr_window(f"anom:dlp:{clean_actor}", dlp_inc, window_s=self._window_s)
                if dlp_inc
                else adapter.get_window(f"anom:dlp:{clean_actor}", window_s=self._window_s)
            )
            total_auth = int(
                adapter.incr_window(f"anom:auth:{clean_actor}", auth_inc, window_s=self._window_s)
                if auth_inc
                else adapter.get_window(f"anom:auth:{clean_actor}", window_s=self._window_s)
            )
        else:
            req_count = 0
            total_cost = 0.0
            total_dlp = 0
            total_auth = 0

        with self._lock:
            if adapter is None:
                if clean_actor not in self._events and len(self._events) >= 10_000:
                    oldest_actor = next(iter(self._events))
                    self._events.pop(oldest_actor, None)
                buf = self._events.setdefault(clean_actor, deque(maxlen=2048))
                buf.append((now, cost_inc, dlp_inc, auth_inc))
                while buf and buf[0][0] < cutoff:
                    buf.popleft()
                req_count = len(buf)
                total_cost = sum(item[1] for item in buf)
                total_dlp = sum(item[2] for item in buf)
                total_auth = sum(item[3] for item in buf)

            if req_count > self._max_requests:
                raised.append(
                    AnomalyAlert(
                        actor_key=clean_actor,
                        kind="request_burst",
                        value=float(req_count),
                        threshold=float(self._max_requests),
                        window_seconds=self._window_s,
                        timestamp=now,
                        detail=f"{kind}: {req_count} events in {self._window_s:.0f}s",
                    )
                )
            if total_cost > self._max_cost:
                raised.append(
                    AnomalyAlert(
                        actor_key=clean_actor,
                        kind="cost_spike",
                        value=round(total_cost, 6),
                        threshold=self._max_cost,
                        window_seconds=self._window_s,
                        timestamp=now,
                        detail=f"USD spend {total_cost:.2f} exceeded {self._max_cost:.2f}",
                    )
                )
            if total_dlp >= self._max_dlp_hits:
                raised.append(
                    AnomalyAlert(
                        actor_key=clean_actor,
                        kind="dlp_burst",
                        value=float(total_dlp),
                        threshold=float(self._max_dlp_hits),
                        window_seconds=self._window_s,
                        timestamp=now,
                        detail=f"{total_dlp} DLP findings in {self._window_s:.0f}s",
                    )
                )
            if total_auth >= self._max_auth_failures:
                raised.append(
                    AnomalyAlert(
                        actor_key=clean_actor,
                        kind="auth_failure_burst",
                        value=float(total_auth),
                        threshold=float(self._max_auth_failures),
                        window_seconds=self._window_s,
                        timestamp=now,
                        detail=f"{total_auth} auth failures in {self._window_s:.0f}s",
                    )
                )
            for alert in raised:
                self._alerts.append(alert)
            if raised and self._store is not None:
                try:
                    with self._store.transaction():
                        for idx, alert in enumerate(raised):
                            aid = f"anom_{int(alert.timestamp * 1000)}_{os.getpid()}_{id(alert)}_{idx}"
                            self._store.execute(
                                """
                                INSERT INTO dlp_anomaly_alerts (
                                    alert_id, actor_key, kind, value, threshold, window_seconds, ts, detail
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    aid,
                                    alert.actor_key,
                                    alert.kind,
                                    alert.value,
                                    alert.threshold,
                                    alert.window_seconds,
                                    alert.timestamp,
                                    alert.detail,
                                ),
                            )
                except Exception:
                    _log.debug("failed persisting DLP anomaly alert", exc_info=True)
        return raised

    def get_alerts(
        self,
        actor_key: str | None = None,
        *,
        limit: int = 100,
    ) -> list[AnomalyAlert]:
        cap = max(1, int(limit))
        if self._store is not None:
            try:
                if actor_key is not None:
                    rows = self._store.fetchall(
                        "SELECT * FROM dlp_anomaly_alerts WHERE actor_key = ? ORDER BY ts DESC LIMIT ?",
                        (str(actor_key), cap),
                    )
                else:
                    rows = self._store.fetchall(
                        "SELECT * FROM dlp_anomaly_alerts ORDER BY ts DESC LIMIT ?",
                        (cap,),
                    )
                return [
                    AnomalyAlert(
                        actor_key=str(r["actor_key"]),
                        kind=str(r["kind"]),  # type: ignore[arg-type]
                        value=float(r["value"]),
                        threshold=float(r["threshold"]),
                        window_seconds=float(r["window_seconds"]),
                        timestamp=float(r["ts"]),
                        detail=str(r["detail"] or ""),
                    )
                    for r in reversed(rows)
                ]
            except Exception:
                _log.debug("reading persisted DLP anomaly alerts failed", exc_info=True)
        with self._lock:
            items = list(self._alerts)
        if actor_key is not None:
            items = [a for a in items if a.actor_key == actor_key]
        return items[-cap:]


_DLP_LOCK = threading.Lock()
_DEFAULT_DLP_ENGINE: DLPPolicyEngine | None = None
_ANOMALY_LOCK = threading.Lock()
_DEFAULT_ANOMALY_DETECTOR: AnomalyDetector | None = None


def get_dlp_engine() -> DLPPolicyEngine:
    """Return the process-wide persistent :class:`DLPPolicyEngine` singleton."""
    global _DEFAULT_DLP_ENGINE
    with _DLP_LOCK:
        if _DEFAULT_DLP_ENGINE is None:
            _DEFAULT_DLP_ENGINE = DLPPolicyEngine(persist=True)
        return _DEFAULT_DLP_ENGINE


def reset_dlp_engine() -> None:
    """Close and reset the process-wide :class:`DLPPolicyEngine` singleton."""
    global _DEFAULT_DLP_ENGINE
    with _DLP_LOCK:
        inst = _DEFAULT_DLP_ENGINE
        _DEFAULT_DLP_ENGINE = None
    if inst is not None:
        inst.close()


def get_anomaly_detector() -> AnomalyDetector:
    """Return the process-wide persistent :class:`AnomalyDetector` singleton."""
    global _DEFAULT_ANOMALY_DETECTOR
    with _ANOMALY_LOCK:
        if _DEFAULT_ANOMALY_DETECTOR is None:
            _DEFAULT_ANOMALY_DETECTOR = AnomalyDetector(persist=True)
        return _DEFAULT_ANOMALY_DETECTOR


def reset_anomaly_detector() -> None:
    """Close and reset the process-wide :class:`AnomalyDetector` singleton."""
    global _DEFAULT_ANOMALY_DETECTOR
    with _ANOMALY_LOCK:
        inst = _DEFAULT_ANOMALY_DETECTOR
        _DEFAULT_ANOMALY_DETECTOR = None
    if inst is not None:
        inst.close()


__all__ = [
    "AnomalyAlert",
    "AnomalyDetector",
    "DLPDecision",
    "DLPMode",
    "DLPPolicy",
    "DLPPolicyEngine",
    "StreamingDLPFilter",
    "get_anomaly_detector",
    "get_dlp_engine",
    "reset_anomaly_detector",
    "reset_dlp_engine",
]
