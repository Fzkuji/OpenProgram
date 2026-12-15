"""Multi-channel human-in-the-loop approval escalation & signed single-use callback tokens."""
from __future__ import annotations

import base64
import contextlib
from dataclasses import dataclass
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable, Mapping

from openprogram.state.paths import get_state_dir
from openprogram.state.relational import RelationalStore, SchemaMigration, open_relational_store

_ESCALATION_MIGRATIONS = (
    SchemaMigration(
        version=1,
        description="create approval_escalations and approval_tokens tables",
        sql_sqlite=(
            "CREATE TABLE IF NOT EXISTS approval_escalations ("
            "wait_id TEXT PRIMARY KEY, "
            "execution_id TEXT NOT NULL, "
            "session_id TEXT NOT NULL DEFAULT '', "
            "tool TEXT NOT NULL DEFAULT '', "
            "risk_level TEXT NOT NULL DEFAULT 'medium', "
            "current_tier INTEGER NOT NULL DEFAULT 0, "
            "status TEXT NOT NULL DEFAULT 'pending', "
            "created_at REAL NOT NULL, "
            "last_escalated_at REAL NOT NULL, "
            "expires_at REAL NOT NULL, "
            "resolved_at REAL, "
            "resolution TEXT, "
            "resolved_by TEXT, "
            "metadata_json TEXT NOT NULL DEFAULT '{}');"
            "CREATE INDEX IF NOT EXISTS idx_approval_escalations_status ON approval_escalations(status, created_at);"
            "CREATE TABLE IF NOT EXISTS approval_tokens ("
            "nonce TEXT PRIMARY KEY, "
            "wait_id TEXT NOT NULL, "
            "decision TEXT NOT NULL, "
            "scope TEXT NOT NULL, "
            "actor_hint TEXT NOT NULL DEFAULT 'callback', "
            "expires_at REAL NOT NULL, "
            "used_at REAL);"
            "CREATE INDEX IF NOT EXISTS idx_approval_tokens_wait ON approval_tokens(wait_id);"
        ),
    ),
)

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class EscalationTier:
    """One escalation tier with delivery channels and trigger delay in seconds."""

    tier_index: int
    channels: tuple[str, ...]
    delay_seconds: float


@dataclass(frozen=True)
class EscalationPolicy:
    """Escalation schedule and timeout disposition for pending approval waits."""

    tiers: tuple[EscalationTier, ...] = (
        EscalationTier(tier_index=0, channels=("web_ui",), delay_seconds=0.0),
        EscalationTier(tier_index=1, channels=("web_push", "slack"), delay_seconds=30.0),
        EscalationTier(tier_index=2, channels=("webhook",), delay_seconds=120.0),
    )
    timeout_seconds: float = 300.0
    on_timeout: str = "auto_deny"


DEFAULT_ESCALATION_POLICY = EscalationPolicy()


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _resolve_signing_secret(state_dir: Path, explicit: bytes | None) -> bytes:
    if explicit is not None:
        return bytes(explicit)
    env_secret = os.environ.get("OPENPROGRAM_APPROVAL_SIGNING_SECRET", "").strip()
    if env_secret:
        return hashlib.sha256(env_secret.encode("utf-8")).digest()
    key_path = state_dir / "run-state" / ".approval_hmac.key"
    key_path.parent.mkdir(parents=True, exist_ok=True)
    if key_path.exists():
        raw = key_path.read_bytes().strip()
        if len(raw) >= 16:
            return raw
    key = secrets.token_bytes(32)
    fd = os.open(
        key_path,
        os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0),
        0o600,
    )
    try:
        os.write(fd, key)
    finally:
        os.close(fd)
    return key


class ApprovalEscalationRouter:
    """Tracks approval wait escalations across channels and verifies signed callback tokens."""

    def __init__(
        self,
        *,
        db_path: Path | None = None,
        policy: EscalationPolicy = DEFAULT_ESCALATION_POLICY,
        signing_secret: bytes | None = None,
        store: RelationalStore | None = None,
    ) -> None:
        state_dir = get_state_dir()
        self._db_path = Path(db_path) if db_path is not None else (state_dir / "run-state" / "approval_escalations.db")
        self._policy = policy
        self._secret = _resolve_signing_secret(state_dir, signing_secret)
        self._lock = threading.RLock()
        self._store = store or open_relational_store("approval_escalations", self._db_path)
        self._store.apply_migrations("approval_escalations", _ESCALATION_MIGRATIONS)

    @property
    def _conn(self) -> RelationalStore:
        return self._store

    def close(self) -> None:
        with self._lock:
            self._store.close()

    @staticmethod
    def _row_to_dict(row: Any | None) -> dict[str, Any] | None:
        if row is None:
            return None
        try:
            meta = json.loads(row["metadata_json"] or "{}")
        except json.JSONDecodeError:
            meta = {}
        return {
            "wait_id": row["wait_id"],
            "execution_id": row["execution_id"],
            "session_id": row["session_id"],
            "tool": row["tool"],
            "risk_level": row["risk_level"],
            "current_tier": int(row["current_tier"]),
            "status": row["status"],
            "created_at": float(row["created_at"]),
            "last_escalated_at": float(row["last_escalated_at"]),
            "expires_at": float(row["expires_at"]),
            "resolved_at": float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            "resolution": row["resolution"],
            "resolved_by": row["resolved_by"],
            "metadata": meta if isinstance(meta, dict) else {},
        }

    def register_wait(
        self,
        wait_id: str,
        *,
        execution_id: str,
        session_id: str = "",
        tool: str = "",
        risk_level: str = "medium",
        expires_at: float | None = None,
        metadata: Mapping[str, Any] | None = None,
        now: float | None = None,
    ) -> dict[str, Any]:
        ts = time.time() if now is None else float(now)
        deadline = (
            float(expires_at)
            if expires_at is not None and float(expires_at) > 0
            else ts + float(self._policy.timeout_seconds)
        )
        meta_json = json.dumps(dict(metadata or {}), ensure_ascii=False, default=str)
        with self._lock:
            with self._store.transaction():
                existing = self._store.fetchone(
                    "SELECT * FROM approval_escalations WHERE wait_id = ?", (wait_id,)
                )
                if existing is not None:
                    return self._row_to_dict(existing)  # type: ignore[return-value]
                self._store.execute(
                    """
                    INSERT INTO approval_escalations (
                        wait_id, execution_id, session_id, tool, risk_level,
                        current_tier, status, created_at, last_escalated_at,
                        expires_at, metadata_json
                    ) VALUES (?, ?, ?, ?, ?, 0, 'pending', ?, ?, ?, ?)
                    """,
                    (
                        str(wait_id),
                        str(execution_id),
                        str(session_id or ""),
                        str(tool or ""),
                        str(risk_level or "medium"),
                        ts,
                        ts,
                        deadline,
                        meta_json,
                    ),
                )
                row = self._store.fetchone(
                    "SELECT * FROM approval_escalations WHERE wait_id = ?", (wait_id,)
                )
            return self._row_to_dict(row)  # type: ignore[return-value]

    def get_escalation(self, wait_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._store.fetchone(
                "SELECT * FROM approval_escalations WHERE wait_id = ?", (wait_id,)
            )
            return self._row_to_dict(row)

    def list_pending(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM approval_escalations WHERE status = 'pending' ORDER BY created_at ASC"
            )
            return [self._row_to_dict(r) for r in rows if r is not None]  # type: ignore[misc]

    def issue_signed_token(
        self,
        wait_id: str,
        decision: str,
        *,
        scope: str = "once",
        actor_hint: str = "callback",
        ttl_seconds: float = 600.0,
        now: float | None = None,
    ) -> str:
        norm_decision = str(decision or "").strip().lower()
        if norm_decision not in {"approve", "deny"}:
            raise ValueError("decision must be 'approve' or 'deny'")
        norm_scope = str(scope or "once").strip().lower()
        if norm_scope not in {"once", "session", "always"}:
            raise ValueError("scope must be one of 'once', 'session', 'always'")
        ts = time.time() if now is None else float(now)
        exp = ts + max(1.0, float(ttl_seconds))
        nonce = secrets.token_urlsafe(16)
        payload = {
            "w": str(wait_id),
            "d": norm_decision,
            "s": norm_scope,
            "n": nonce,
            "e": round(exp, 3),
            "a": str(actor_hint or "callback"),
        }
        payload_b64 = _b64u_encode(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        sig = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        token = f"{payload_b64}.{_b64u_encode(sig)}"
        with self._lock:
            self._store.execute(
                """
                INSERT INTO approval_tokens (nonce, wait_id, decision, scope, actor_hint, expires_at, used_at)
                VALUES (?, ?, ?, ?, ?, ?, NULL)
                """,
                (nonce, str(wait_id), norm_decision, norm_scope, str(actor_hint or "callback"), exp),
            )
        return token

    def verify_and_consume_token(self, token: str, *, now: float | None = None) -> dict[str, Any]:
        """Verify HMAC signature, expiry, and atomically mark a single-use token consumed."""
        if not isinstance(token, str) or "." not in token:
            raise ValueError("invalid_signature")
        parts = token.split(".", 1)
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise ValueError("invalid_signature")
        payload_b64, sig_b64 = parts
        expected_sig = _b64u_encode(
            hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        )
        if not hmac.compare_digest(sig_b64, expected_sig):
            raise ValueError("invalid_signature")
        try:
            payload = json.loads(_b64u_decode(payload_b64).decode("utf-8"))
        except Exception as exc:
            raise ValueError("invalid_signature") from exc
        if not isinstance(payload, dict):
            raise ValueError("invalid_signature")
        nonce = str(payload.get("n") or "")
        wait_id = str(payload.get("w") or "")
        decision = str(payload.get("d") or "")
        scope = str(payload.get("s") or "once")
        actor_hint = str(payload.get("a") or "callback")
        exp = float(payload.get("e") or 0.0)
        ts = time.time() if now is None else float(now)
        if not nonce or not wait_id or decision not in {"approve", "deny"}:
            raise ValueError("invalid_signature")
        with self._lock:
            with self._store.transaction():
                row = self._store.fetchone(
                    "SELECT * FROM approval_tokens WHERE nonce = ?", (nonce,)
                )
                if row is None:
                    raise ValueError("unknown_token")
                if float(row["expires_at"]) <= ts or exp <= ts:
                    raise ValueError("token_expired")
                if row["used_at"] is not None:
                    raise ValueError("token_already_used")
                cur = self._store.execute(
                    "UPDATE approval_tokens SET used_at = ? WHERE nonce = ? AND used_at IS NULL",
                    (ts, nonce),
                )
                if cur.rowcount != 1:
                    raise ValueError("token_already_used")
        return {
            "nonce": nonce,
            "wait_id": wait_id,
            "decision": decision,
            "scope": scope,
            "actor_hint": actor_hint,
            "expires_at": exp,
            "consumed_at": ts,
        }

    def evaluate_due_escalations(
        self,
        *,
        now: float | None = None,
        dispatcher: Callable[[str, dict[str, Any]], None] | None = None,
        store: Any = None,
    ) -> list[dict[str, Any]]:
        """Advance due pending escalations across tiers or auto-deny timed-out waits."""
        ts = time.time() if now is None else float(now)
        actions: list[dict[str, Any]] = []
        tiers = sorted(self._policy.tiers, key=lambda t: t.tier_index)
        with self._lock:
            rows = self._store.fetchall(
                "SELECT * FROM approval_escalations WHERE status = 'pending' ORDER BY created_at ASC"
            )
            for row in rows:
                record = self._row_to_dict(row)
                assert record is not None
                wait_id = record["wait_id"]
                created_at = record["created_at"]
                expires_at = record["expires_at"]
                current_tier = record["current_tier"]
                if expires_at > 0 and ts >= expires_at and self._policy.on_timeout == "auto_deny":
                    self._store.execute(
                        """
                        UPDATE approval_escalations
                        SET status = 'timed_out', resolved_at = ?, resolution = 'deny', resolved_by = 'escalation:timeout'
                        WHERE wait_id = ? AND status = 'pending'
                        """,
                        (ts, wait_id),
                    )
                    if store is not None:
                        try:
                            self.resolve_durable_wait(
                                wait_id,
                                decision="deny",
                                reason="approval_escalation_timeout",
                                actor={"kind": "system", "id": "approval_escalation", "principal_id": "system"},
                                store=store,
                            )
                        except Exception:
                            _log.debug("Auto-deny on timed out wait %s skipped", wait_id, exc_info=True)
                    action = {
                        "action": "timed_out",
                        "decision": "deny",
                        "wait_id": wait_id,
                        "execution_id": record["execution_id"],
                        "session_id": record["session_id"],
                    }
                    self._emit_action(dispatcher, "timeout", action)
                    try:
                        # The card is taken back where it is shown: left up, it took
                        # an answer that could no longer be accepted.
                        from openprogram.runtime.events import emit_ws_frame
                        emit_ws_frame({"type": "question.rejected", "data": {
                            "id": wait_id, "session_id": record["session_id"], "reason": "timeout"}})
                    except Exception:
                        _log.debug("Timed out approval %s not taken back on screen", wait_id, exc_info=True)
                    actions.append(action)
                    continue

                elapsed = max(0.0, ts - created_at)
                target_tier: EscalationTier | None = None
                for tier in tiers:
                    if tier.tier_index > current_tier and elapsed >= tier.delay_seconds:
                        target_tier = tier
                if target_tier is None:
                    continue
                self._store.execute(
                    """
                    UPDATE approval_escalations
                    SET current_tier = ?, last_escalated_at = ?
                    WHERE wait_id = ? AND status = 'pending'
                    """,
                    (target_tier.tier_index, ts, wait_id),
                )
                for channel in target_tier.channels:
                    payload = {
                        "action": "escalated",
                        "wait_id": wait_id,
                        "execution_id": record["execution_id"],
                        "session_id": record["session_id"],
                        "tool": record["tool"],
                        "risk_level": record["risk_level"],
                        "tier": target_tier.tier_index,
                        "channel": channel,
                        "elapsed_seconds": round(elapsed, 2),
                    }
                    self._emit_action(dispatcher, channel, payload)
                    actions.append(payload)
        return actions

    @staticmethod
    def _emit_action(
        dispatcher: Callable[[str, dict[str, Any]], None] | None,
        channel: str,
        payload: dict[str, Any],
    ) -> None:
        if dispatcher is not None:
            dispatcher(channel, payload)
            return
        try:
            from openprogram.runtime.events import emit_safe

            emit_safe("approval.escalated", "permissions", payload, {"session": payload.get("session_id")})
        except Exception:
            _log.debug("Failed emitting approval escalation event", exc_info=True)

    def mark_resolved(
        self,
        wait_id: str,
        *,
        decision: str,
        resolved_by: str,
        now: float | None = None,
    ) -> dict[str, Any] | None:
        ts = time.time() if now is None else float(now)
        with self._lock:
            with self._store.transaction():
                row = self._store.fetchone(
                    "SELECT * FROM approval_escalations WHERE wait_id = ?", (wait_id,)
                )
                if row is None:
                    return None
                if row["status"] == "pending":
                    self._store.execute(
                        """
                        UPDATE approval_escalations
                        SET status = 'resolved', resolved_at = ?, resolution = ?, resolved_by = ?
                        WHERE wait_id = ? AND status = 'pending'
                        """,
                        (ts, str(decision), str(resolved_by), wait_id),
                    )
                    row = self._store.fetchone(
                        "SELECT * FROM approval_escalations WHERE wait_id = ?", (wait_id,)
                    )
            return self._row_to_dict(row)

    def resolve_durable_wait(
        self,
        wait_id: str,
        *,
        decision: str,
        scope: str = "once",
        reason: str = "",
        actor: Mapping[str, Any] | None = None,
        store: Any = None,
    ) -> dict[str, Any]:
        """Resolve a DurableWaitStore approval wait idempotently and close escalation tracking."""
        from openprogram.runtime.execution import default_store
        from openprogram.runtime.execution.model import CommandKind
        from openprogram.runtime.execution.waits import DurableWaitStore, WaitStatus

        norm_decision = str(decision or "").strip().lower()
        if norm_decision not in {"approve", "deny"}:
            raise ValueError("decision must be 'approve' or 'deny'")
        norm_scope = str(scope or "once").strip().lower()
        if norm_scope not in {"once", "session", "always", "always_path"}:
            raise ValueError("invalid approval scope")

        exec_store = store if store is not None else default_store()
        waits = DurableWaitStore(exec_store)
        wait = waits.get_wait(wait_id)
        if wait is None:
            raise LookupError(f"wait not found: {wait_id}")

        actor_dict = dict(actor or {"kind": "owner", "id": "approval_escalation", "principal_id": "owner"})
        actor_id = str(actor_dict.get("principal_id") or actor_dict.get("id") or "unknown")
        if wait.status in {
            WaitStatus.RESOLVED,
            WaitStatus.DECLINED,
            WaitStatus.EXPIRED,
            WaitStatus.CANCELLED,
        }:
            self.mark_resolved(wait_id, decision=norm_decision, resolved_by=actor_id)
            return {
                "wait_id": wait_id,
                "execution_id": wait.execution_id,
                "status": wait.status.value,
                "outcome": wait.outcome,
                "already_resolved": True,
            }

        execution = exec_store.get_execution(wait.execution_id)
        if execution is None:
            raise LookupError(f"execution not found: {wait.execution_id}")

        # Route through Four-Eyes Quorum whenever an approval quorum exists or ABAC requires >=2 approvers.
        from openprogram.runtime.execution.waits import (
            resolve_wait_requester_actor,
            resolve_wait_workspace_id,
        )
        from openprogram.runtime.permissions.approvals.quorum import QuorumApprovalEvaluator
        from openprogram.state.session_collab import (
            get_session_collab_store,
            has_initialized_collab_store,
        )

        wait_ws = resolve_wait_workspace_id(wait, execution)
        req_actor = resolve_wait_requester_actor(wait, actor_dict)

        q_eval = QuorumApprovalEvaluator(wait_store=waits)
        existing_q = get_session_collab_store().get_quorum(wait_id) if has_initialized_collab_store() else None
        if existing_q is None and wait.kind in {"approval", "confirm"}:
            req_doc = dict(wait.request) if isinstance(wait.request, Mapping) else {}
            req_n = q_eval.check_policy_quorum(
                actor=req_actor,
                action=str(req_doc.get("tool") or req_doc.get("action") or wait.kind),
                resource=req_doc,
                workspace_id=wait_ws,
            )
            if req_n >= 2:
                try:
                    existing_q = q_eval.open_quorum(
                        approval_id=wait_id,
                        workspace_id=wait_ws,
                        session_id=getattr(execution, "session_id", None),
                        execution_id=wait.execution_id,
                        action_summary=str(req_doc.get("summary") or req_doc.get("tool") or wait.kind),
                        required_approvals=req_n,
                        created_by=actor_id,
                    )
                except ValueError as exc:
                    if "quorum_already_exists" in str(exc):
                        existing_q = get_session_collab_store().get_quorum(wait_id)
                    else:
                        raise

        if existing_q is not None:
            is_canonical_owner = (
                str(actor_dict.get("authority_tier") or "").lower() == "owner"
                or str(actor_dict.get("speaker_kind") or "").lower() == "owner"
                or str(actor_dict.get("kind") or "").lower() in {"owner", "system"}
                or "*" in (actor_dict.get("scopes") or ())
            )
            eff_role = "owner" if is_canonical_owner else None
            qres = q_eval.vote(
                wait_id,
                principal_id=actor_id,
                decision="approve" if norm_decision == "approve" else "reject",
                role=eff_role,
                comment=reason,
                scope=norm_scope,
                workspace_id=None if eff_role == "owner" else wait_ws,
                wait_store=waits,
            )
            if qres["wait_resolved"]:
                self.mark_resolved(wait_id, decision=norm_decision, resolved_by=actor_id)
                resolved_wait = waits.get_wait(wait_id)
                return {
                    "wait_id": wait_id,
                    "execution_id": wait.execution_id,
                    "status": resolved_wait.status.value if resolved_wait else qres["quorum"]["status"],
                    "outcome": resolved_wait.outcome if resolved_wait else norm_decision,
                    "decision": norm_decision,
                    "scope": norm_scope if norm_decision == "approve" else None,
                    "quorum": qres["quorum"],
                    "wait_resolved": True,
                    "wait_resumed": bool(qres.get("wait_resumed")),
                    "already_resolved": False,
                }
            return {
                "wait_id": wait_id,
                "execution_id": wait.execution_id,
                "status": "pending_quorum",
                "outcome": "pending_quorum",
                "decision": norm_decision,
                "quorum": qres["quorum"],
                "wait_resolved": False,
                "wait_resumed": False,
                "already_resolved": False,
            }

        cmd_id = f"cmd_{secrets.token_hex(12)}"
        if norm_decision == "approve":
            if wait.kind == "approval":
                answer: Any = {"answer": "allow", "scope": norm_scope}
            elif wait.kind == "confirm":
                answer = True
            else:
                answer = {"answer": "allow", "scope": norm_scope}
            kind = CommandKind.WAIT_ANSWER
        else:
            answer = str(reason or "denied")
            kind = CommandKind.WAIT_DECLINE

        command, updated_wait, _dup = waits.resolve_with_command(
            command_id=cmd_id,
            execution_id=wait.execution_id,
            expected_version=execution.status_version,
            actor=actor_dict,
            kind=kind,
            wait_id=wait_id,
            generation=wait.claim_generation,
            answer=answer,
        )
        self.mark_resolved(wait_id, decision=norm_decision, resolved_by=actor_id)
        try:
            from openprogram.state.audit_chain import get_audit_chain_store

            get_audit_chain_store().append(
                category="approval",
                action="approval.decided",
                outcome=norm_decision,
                actor_principal=actor_id,
                resource=f"wait:{wait_id}",
                metadata={"execution_id": wait.execution_id, "scope": norm_scope},
            )
        except Exception:
            _log.debug("Audit chain append skipped for approval %s", wait_id, exc_info=True)
        return {
            "wait_id": updated_wait.wait_id,
            "execution_id": updated_wait.execution_id,
            "command_id": command.command_id,
            "status": updated_wait.status.value,
            "outcome": updated_wait.outcome,
            "decision": norm_decision,
            "scope": norm_scope if norm_decision == "approve" else None,
            "already_resolved": False,
        }


_ROUTER_LOCK = threading.Lock()
_DEFAULT_ROUTER: ApprovalEscalationRouter | None = None


def get_approval_escalation_router() -> ApprovalEscalationRouter:
    """Return process-wide ApprovalEscalationRouter singleton."""
    global _DEFAULT_ROUTER
    with _ROUTER_LOCK:
        if _DEFAULT_ROUTER is None:
            _DEFAULT_ROUTER = ApprovalEscalationRouter()
        return _DEFAULT_ROUTER


def reset_approval_escalation_router() -> None:
    """Close and reset process-wide ApprovalEscalationRouter singleton."""
    global _DEFAULT_ROUTER
    with _ROUTER_LOCK:
        if _DEFAULT_ROUTER is not None:
            _DEFAULT_ROUTER.close()
            _DEFAULT_ROUTER = None


def _on_approval_wait_opened(record: Any, *, session_id: str = "") -> None:
    get_approval_escalation_router().register_wait(
        record.wait_id,
        execution_id=record.execution_id,
        session_id=session_id,
        tool=str(record.request.get("tool") or ""),
        risk_level=str(record.request.get("risk_level") or "medium"),
        expires_at=record.expires_at if record.expires_at > 0 else None,
        metadata={
            "attempt_id": record.attempt_id,
            "generation": record.generation,
        },
    )


def _on_approval_wait_resolved(
    wait_id: str,
    *,
    decision: str,
    resolved_by: str,
) -> None:
    if (
        _DEFAULT_ROUTER is None
        and not (get_state_dir() / "run-state" / "approval_escalations.db").exists()
    ):
        return
    get_approval_escalation_router().mark_resolved(
        wait_id,
        decision=decision,
        resolved_by=resolved_by,
    )


def install_approval_wait_hooks() -> None:
    """Bind approval escalation lifecycle observers onto ``DurableWaitStore``."""
    from openprogram.runtime.execution.waits import register_approval_wait_hooks

    register_approval_wait_hooks(
        on_open=_on_approval_wait_opened,
        on_resolve=_on_approval_wait_resolved,
    )


try:
    install_approval_wait_hooks()
except Exception:
    _log.debug("approval wait hook registration deferred", exc_info=True)


__all__ = [
    "ApprovalEscalationRouter",
    "DEFAULT_ESCALATION_POLICY",
    "EscalationPolicy",
    "EscalationTier",
    "get_approval_escalation_router",
    "install_approval_wait_hooks",
    "reset_approval_escalation_router",
]
