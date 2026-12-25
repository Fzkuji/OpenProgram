"""Execution-owned durable question and approval waits.

Wait records are canonical state in the execution store.  Local
events may wake a currently running Python thread, but never decide whether a
question is open, answered, declined, expired, or cancelled.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import threading
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from typing import Any, Callable, Mapping

from openprogram.host._platform import changes as _changes

from .model import CommandKind, CommandStatus, ControlCommand, ExecutionStatus, _json
from .store import ExecutionConflict, ExecutionStore

_log = logging.getLogger(__name__)
_APPROVAL_WAIT_ON_OPEN: Callable[..., None] | None = None
_APPROVAL_WAIT_ON_RESOLVE: Callable[..., None] | None = None
_WAIT_LISTENERS_LOCK = threading.Lock()
_WAIT_CHANGE_LISTENERS: set[Callable[[str, str, str], None]] = set()


def register_wait_change_listener(cb: Callable[[str, str, str], None]) -> None:
    """Register a thread-safe callback invoked after durable wait open/settlement commits."""
    if cb is not None:
        with _WAIT_LISTENERS_LOCK:
            _WAIT_CHANGE_LISTENERS.add(cb)


def unregister_wait_change_listener(cb: Callable[[str, str, str], None]) -> None:
    """Remove a previously registered durable wait change listener."""
    with _WAIT_LISTENERS_LOCK:
        _WAIT_CHANGE_LISTENERS.discard(cb)


def _notify_wait_change(event_kind: str, wait_id: str, execution_id: str) -> None:
    with _WAIT_LISTENERS_LOCK:
        listeners = tuple(_WAIT_CHANGE_LISTENERS)
    for cb in listeners:
        try:
            cb(event_kind, wait_id, execution_id)
        except Exception:
            _log.debug("wait change listener failed for %s (%s)", wait_id, event_kind, exc_info=True)


def _clear_distributed_wait(wait_id: str) -> None:
    wid = str(wait_id or "").strip()
    if not wid:
        return
    try:
        from .store.distributed_wait_bridge import get_distributed_wait_bridge

        get_distributed_wait_bridge().clear_wait(wid)
    except Exception:
        _log.debug("distributed wait clear failed for %s", wid, exc_info=True)


def register_approval_wait_hooks(
    *,
    on_open: Callable[..., None] | None = None,
    on_resolve: Callable[..., None] | None = None,
) -> None:
    """Register lifecycle hooks for approval wait creation and resolution."""
    global _APPROVAL_WAIT_ON_OPEN, _APPROVAL_WAIT_ON_RESOLVE
    _APPROVAL_WAIT_ON_OPEN = on_open
    _APPROVAL_WAIT_ON_RESOLVE = on_resolve


#: A conversation's open system-access waits changed. A wait opens and closes
#: with its run's pause and resume, so the run's lifecycle signals it
#: (``event_effects``) for the run's session and the sessions above it.
SYSTEM_ACCESS_WAITS_TOPIC = "system_access.waits"
#: The operating system announces no permission grant, so while a
#: system-access wait is open the reconciler probes this often.
SYSTEM_ACCESS_PROBE_SECONDS = 5.0
_changes.publish(SYSTEM_ACCESS_WAITS_TOPIC)


class WaitStatus(str, Enum):
    OPEN = "open"
    CLAIMED = "claimed"
    RESOLVED = "resolved"
    DECLINED = "declined"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


_TERMINAL_WAIT_STATUSES = frozenset({
    WaitStatus.RESOLVED, WaitStatus.DECLINED, WaitStatus.EXPIRED, WaitStatus.CANCELLED,
})
_WAIT_KINDS = frozenset({"ask", "confirm", "approval", "form", "ask_many", "system_access", "human_takeover", "secure_input"})
_HUMAN_TAKEOVER_ACTIONS = frozenset({"handback", "resume", "completed", "cancel"})
_MAX_WAIT_REQUEST_BYTES = 256 * 1024
_MAX_WAIT_ANSWER_BYTES = 64 * 1024
#: What an approval is answered with. Anything else is refused here, so a resolved approval is a yes.
APPROVAL_ANSWERS = frozenset({"approve", "allow", "允许", "yes", "是"})
_APPROVAL_SCOPES = frozenset({"once", "session", "always"})
#: The whole answer kept for a protected form (``approvals/secure_input.py``): that it was filled in.
SECURE_INPUT_ANSWER = {"status": "filled"}
_CONFIRM_ANSWERS = frozenset({"确认", "取消", "yes", "no", "y", "n", "true", "false", "ok" , "是", "否"})


@dataclass(frozen=True)
class WaitRecord:
    wait_id: str
    execution_id: str
    attempt_id: str
    generation: int
    checkpoint_id: str | None
    kind: str
    request_ref: str
    request_hash: str
    policy_snapshot_ref: str
    status: WaitStatus
    claim_generation: int
    claim_owner: str | None
    claim_expires_at: float | None
    answer_ref: str | None
    outcome: str | None
    created_at: float
    expires_at: float  # Zero means no deadline; claim leases still expire.
    resolved_at: float | None
    updated_at: float
    request: Mapping[str, Any]
    policy_snapshot: Mapping[str, Any]
    answer: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "wait_id": self.wait_id, "execution_id": self.execution_id,
            "attempt_id": self.attempt_id, "generation": self.generation,
            "checkpoint_id": self.checkpoint_id, "kind": self.kind,
            "request_ref": self.request_ref, "request_hash": self.request_hash,
            "policy_snapshot_ref": self.policy_snapshot_ref,
            "status": self.status.value, "claim_generation": self.claim_generation,
            "claim_owner": self.claim_owner, "claim_expires_at": self.claim_expires_at,
            "answer_ref": self.answer_ref, "outcome": self.outcome,
            "created_at": self.created_at, "expires_at": self.expires_at,
            "resolved_at": self.resolved_at, "updated_at": self.updated_at,
            "request": shown_request(self.kind, self.request), "policy_snapshot": dict(self.policy_snapshot),
            "answer": self.answer,
        }


def shown_request(kind: str, request: Mapping[str, Any]) -> dict[str, Any]:
    """What a client reads of a wait's request: an approval keeps facts, and the words of its card are made here."""
    if kind != "approval":
        return dict(request)
    from openprogram.runtime.permissions.approvals.card_text import card_fields
    return {**request, **card_fields(request)}


def question_frame_data(wait: WaitRecord, *, session_id: str | None,
                        expected_version: int) -> dict[str, Any]:
    """The one client view of an open question or approval.

    The live ``question.asked`` frame, its replay on a session load and the
    REST recovery list all send this shape, so a card drawn after a reload
    shows what the live card showed: the reviewed ``shown_args`` (a retry's
    candidate, say) rather than the raw call arguments.
    """
    request = shown_request(wait.kind, wait.request)
    return {
        "id": wait.wait_id,
        "session_id": session_id,
        "kind": wait.kind,
        "execution_id": wait.execution_id,
        "wait_generation": wait.claim_generation,
        "expected_version": expected_version,
        "allowed_scopes": wait.policy_snapshot.get("allowed_scopes"),
        "prompt": request.get("prompt", ""),
        "options": request.get("options", []),
        "multi": request.get("multi", False),
        "allow_custom": request.get("allow_custom", True),
        "detail": request.get("detail", ""),
        # kind="form" carries its field schema; kind="ask_many" its
        # questions list.
        "schema": request.get("schema", {}),
        "questions": request.get("questions", []),
        "tool": request.get("tool"),
        "args": request.get("shown_args", request.get("args")),
        "risk_level": request.get("risk_level"),
        # An approval: why it is asked and the rules a longer yes keeps, and its words in Chinese.
        **{key: request[key] for key in ("prompt_zh", "options_zh", "reason", "reason_zh") if request.get(key)},
        # A foreground sub-agent's card in its caller's conversation names it.
        **({"asked_by": request["asked_by"]} if request.get("asked_by") else {}),
        # kind="secure_input": the page or command that asks, and the fields.
        **({"secure_form": request["secure_form"]} if request.get("secure_form") else {}),
        **({"visual_id": request["visual_id"]} if request.get("visual_id") else {}),
        **({"takeover_url": request["takeover_url"]} if request.get("takeover_url") else {}),
        **({"takeover_reason": request["takeover_reason"]} if request.get("takeover_reason") else {}),
        "created_at": wait.created_at,
        "expires_at": wait.expires_at,
    }


def announce_question(data: Mapping[str, Any], publish: Callable[[dict], None] | None = None) -> None:
    """Tell everyone who can answer that a question or approval is open.

    The connected clients draw the ``question.asked`` frame, sent through
    ``publish`` (the turn's own event sink) or the shared stream. A chat app
    has no such client: the channels' bridge posts the question there, and it
    listens to the ``question.asked`` event, not to frames.
    """
    from openprogram.runtime.events import emit_safe, emit_ws_frame

    try:
        (publish or emit_ws_frame)({"type": "question.asked", "data": data})
    finally:
        session = {"session": data.get("session_id") or ""}
        emit_safe("question.asked", "agent", dict(data), session)
        # Claude Code's Notification hooks hear of it; ``kind`` is what their matchers name.
        approval = data.get("kind") == "approval"
        emit_safe("notification.emit", "agent", {
            "title": "Approval needed" if approval else "Question",
            "message": str(data.get("prompt") or data.get("tool") or ""), "level": "info",
            "kind": "permission_prompt" if approval else "agent_needs_input",
            "session_id": data.get("session_id") or "",
        }, session)


def resolve_wait_workspace_id(wait_rec: Any, exec_rec: Any = None, *, fallback: str = "default") -> str:
    """Resolve canonical workspace_id for *wait_rec*: ``wait.request['workspace_id']`` -> exec -> session project."""
    req = getattr(wait_rec, "request", None) if wait_rec is not None else None
    if isinstance(req, Mapping):
        req_ws = str(req.get("workspace_id") or "").strip()
        if req_ws:
            return req_ws
    if exec_rec is not None:
        ew = str(getattr(exec_rec, "workspace_id", "") or "").strip()
        if ew:
            return ew
        sid = getattr(exec_rec, "session_id", None)
        if sid:
            with contextlib.suppress(Exception):
                from openprogram.runtime.execution.projections.public import project_id_for_session

                pws = str(project_id_for_session(sid) or "").strip()
                if pws:
                    return pws
    if isinstance(req, Mapping):
        sid = req.get("asked_in_session") or req.get("session_id")
        if sid:
            with contextlib.suppress(Exception):
                from openprogram.runtime.execution.projections.public import project_id_for_session

                pws = str(project_id_for_session(str(sid)) or "").strip()
                if pws:
                    return pws
    return fallback


def publish_wait_opened(
    record: Any,
    *,
    executions: Any = None,
    exec_rec: Any = None,
    session_id: str | None = None,
) -> None:
    """Broadcast wait-open hooks and publish open wait metadata to the distributed bridge."""
    if record is None:
        return
    from openprogram.state.backend_adapter import distributed_coordination_enabled

    if not (distributed_coordination_enabled() or (record.kind == "approval" and _APPROVAL_WAIT_ON_OPEN is not None)):
        _notify_wait_change("opened", record.wait_id, record.execution_id)
        return
    eff_session = str(session_id or record.request.get("asked_in_session") or "")
    if exec_rec is None and executions is not None and (not eff_session or distributed_coordination_enabled()):
        exec_rec = executions.get_execution(record.execution_id)
    if not eff_session and exec_rec is not None:
        eff_session = str(exec_rec.session_id or "")
    if record.kind == "approval" and _APPROVAL_WAIT_ON_OPEN is not None:
        try:
            _APPROVAL_WAIT_ON_OPEN(record, session_id=eff_session)
        except Exception:
            _log.debug("approval escalation on_open failed for %s", record.wait_id, exc_info=True)
    if distributed_coordination_enabled():
        try:
            from .store.distributed_wait_bridge import get_distributed_wait_bridge

            sess_id = eff_session or str(record.request.get("session_id") or "") or None
            get_distributed_wait_bridge().publish_open_wait(
                record,
                session_id=sess_id,
                workspace_id=resolve_wait_workspace_id(record, exec_rec, fallback=""),
            )
        except Exception:
            _log.debug("distributed wait bridge publish failed for %s", record.wait_id, exc_info=True)
    _notify_wait_change("opened", record.wait_id, record.execution_id)


def resolve_wait_requester_actor(wait_rec: Any, fallback_actor: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Return original requester actor attributes from *wait_rec.request* for ABAC quorum checks."""
    req = getattr(wait_rec, "request", None) if wait_rec is not None else None
    if isinstance(req, Mapping):
        for key in ("requester_actor", "actor"):
            candidate = req.get(key)
            if isinstance(candidate, Mapping) and candidate:
                return dict(candidate)
        if req.get("requester_principal_id") or req.get("requester_role") or req.get("requester_kind"):
            return {
                "kind": str(req.get("requester_kind") or "agent"),
                "principal_id": str(req.get("requester_principal_id") or ""),
                "role": str(req.get("requester_role") or ""),
            }
    return dict(fallback_actor) if isinstance(fallback_actor, Mapping) else {}


def _extract_abac_quorum_min(abac_decision: Any) -> int:
    if getattr(abac_decision, "effect", None) != "require_approval":
        return 1
    req_n = 1
    for matched in getattr(abac_decision, "matched_rules", ()) or ():
        reason = str(matched.get("reason") or "")
        if "quorum=" in reason:
            tail = reason.split("quorum=", 1)[1].split()[0].strip(",;")
            if tail.isdigit():
                req_n = max(req_n, max(2, min(int(tail), 10)))
    dec_reason = str(getattr(abac_decision, "reason", "") or "").lower()
    if req_n < 2 and ("four_eyes" in dec_reason or "quorum" in dec_reason):
        req_n = 2
    return req_n


class DurableWaitStore:
    """One wait authority for questions and approvals."""

    def __init__(self, executions: ExecutionStore) -> None:
        self.executions = executions

    @staticmethod
    def _encode(value: Mapping[str, Any] | Any, *, limit: int, field: str) -> bytes:
        try:
            encoded = _json(value).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise ExecutionConflict("invalid_wait", f"{field} must be JSON") from exc
        if len(encoded) > limit:
            raise ExecutionConflict("wait_payload_too_large", f"{field} exceeds its size limit")
        return encoded

    def _live_owner_valid(self, connection, execution_id, attempt_id, generation):
        execution = self.executions._require_execution(connection, execution_id)
        attempt = connection.get("attempts", attempt_id)
        return (
            execution.status is ExecutionStatus.RUNNING
            and execution.current_attempt_id == attempt_id
            and execution.owner_lease.get("generation") == generation
            and attempt is not None and attempt["status"] == "active"
        )

    def cancel_live_waits(self, *, execution_id=None, attempt_id=None,
                          generation=None, producer_id=None, wait_id=None):
        """Close one exited producer's waits, or all orphaned live waits."""
        closed = []
        closed_execs: dict[str, str] = {}
        closed_approvals = []
        now = time.time()
        with self.executions._transaction() as connection:
            rows = connection.rows("execution_waits", status=["open", "claimed"])
            for row in rows:
                if wait_id is not None and row["wait_id"] != wait_id:
                    continue
                policy = self._decode_ref(row["execution_id"], row["policy_snapshot_ref"])
                if policy.get("mode") != "live":
                    continue
                if producer_id is not None:
                    if (row["execution_id"] != execution_id or row["attempt_id"] != attempt_id
                            or int(row["generation"]) != generation
                            or policy.get("producer_id") != producer_id):
                        continue
                elif self._live_owner_valid(connection, row["execution_id"], row["attempt_id"], int(row["generation"])):
                    continue
                connection.update(
                    "execution_waits",
                    {
                        "status": "cancelled",
                        "outcome": "cancelled",
                        "claim_owner": None,
                        "claim_expires_at": None,
                        "resolved_at": now,
                        "updated_at": now,
                    },
                    wait_id=row["wait_id"],
                )
                execution = self.executions._require_execution(connection, row["execution_id"])
                self.executions._append_event(
                    connection, execution_id=row["execution_id"],
                    execution_version=execution.status_version, kind="execution.wait.cancelled",
                    payload={"wait_id": row["wait_id"], "reason": "live_owner_ended"}, created_at=now,
                )
                closed.append(row["wait_id"])
                closed_execs[row["wait_id"]] = str(row["execution_id"])
                if row["kind"] == "approval":
                    closed_approvals.append(row["wait_id"])
        if closed_approvals and _APPROVAL_WAIT_ON_RESOLVE is not None:
            for wid in closed_approvals:
                try:
                    _APPROVAL_WAIT_ON_RESOLVE(
                        wid,
                        decision="cancelled",
                        resolved_by="live_owner_ended",
                    )
                except Exception:
                    _log.debug("approval escalation cancel sync skipped", exc_info=True)
        for wid in closed:
            _clear_distributed_wait(wid)
            _notify_wait_change("cancelled", wid, closed_execs.get(wid, ""))
        return tuple(closed)

    def open_wait(
        self,
        *,
        execution_id: str,
        attempt_id: str,
        generation: int,
        kind: str,
        request: Mapping[str, Any],
        policy_snapshot: Mapping[str, Any],
        expires_at: float,
        checkpoint_id: str | None = None,
        wait_id: str | None = None,
    ) -> WaitRecord:
        with self.executions._transaction() as connection:
            wait_id = self._open_in_transaction(
                connection,
                execution_id=execution_id,
                attempt_id=attempt_id,
                generation=generation,
                kind=kind,
                request=request,
                policy_snapshot=policy_snapshot,
                expires_at=expires_at,
                checkpoint_id=checkpoint_id,
                wait_id=wait_id,
            )
        record = self.get_wait(wait_id)
        assert record is not None
        publish_wait_opened(record, executions=self.executions)
        return record

    def _open_in_transaction(
        self,
        connection,
        *,
        execution_id: str,
        attempt_id: str,
        generation: int,
        kind: str,
        request: Mapping[str, Any],
        policy_snapshot: Mapping[str, Any],
        expires_at: float,
        checkpoint_id: str | None = None,
        wait_id: str | None = None,
    ) -> str:
        """Write one open wait while the caller holds the execution transaction.

        The public ``open_wait`` method and a safe-point handoff use the
        same validation and write path.  The latter publishes its checkpoint,
        wait, execution state, and ended attempt in one transaction.
        """
        if kind not in _WAIT_KINDS:
            raise ExecutionConflict("invalid_wait_kind", "unsupported wait kind")
        if not execution_id or not attempt_id or type(generation) is not int:
            raise ExecutionConflict("invalid_wait", "execution, attempt, and generation are required")
        if type(expires_at) not in {int, float} or not math.isfinite(expires_at):
            raise ExecutionConflict("invalid_wait", "wait expiry must be numeric")
        request_bytes = self._encode(dict(request), limit=_MAX_WAIT_REQUEST_BYTES, field="request")
        policy_bytes = self._encode(dict(policy_snapshot), limit=_MAX_WAIT_REQUEST_BYTES, field="policy snapshot")
        now = time.time()
        if expires_at != 0 and expires_at <= now:
            raise ExecutionConflict("invalid_wait_expiry", "wait expiry must be in the future")
        wait_id = wait_id or f"wait_{uuid.uuid4().hex}"
        execution = self.executions._require_execution(connection, execution_id)
        if execution.status in {
            ExecutionStatus.COMPLETED, ExecutionStatus.FAILED,
            ExecutionStatus.CANCELLED, ExecutionStatus.INTERRUPTED,
        }:
            raise ExecutionConflict("terminal", "terminal execution cannot open a wait")
        if (
            execution.current_attempt_id != attempt_id
            or execution.owner_lease.get("generation") != generation
        ):
            raise ExecutionConflict("stale_attempt", "wait owner is not the current attempt")
        attempt = connection.get("attempts", attempt_id)
        if attempt is None or attempt["execution_id"] != execution_id or int(attempt["generation"]) != generation or attempt["status"] != "active":
            raise ExecutionConflict("stale_attempt", "wait attempt is no longer active")
        if policy_snapshot.get("mode") == "live":
            if (checkpoint_id is not None or not policy_snapshot.get("producer_id")
                    or not self._live_owner_valid(connection, execution_id, attempt_id, generation)):
                raise ExecutionConflict("stale_live_owner", "live Workflow question requires its current leased owner")
        if checkpoint_id is not None:
            checkpoint = connection.get("checkpoints", checkpoint_id)
            if checkpoint is None or checkpoint["execution_id"] != execution_id:
                raise ExecutionConflict("invalid_checkpoint", "wait checkpoint belongs to another execution")
        request_blob = self.executions._put_state_blob_in_transaction(
            connection, execution_id=execution_id, payload=request_bytes,
            media_type="application/json", schema_version=1,
        )
        policy_blob = self.executions._put_state_blob_in_transaction(
            connection, execution_id=execution_id, payload=policy_bytes,
            media_type="application/json", schema_version=1,
        )
        try:
            connection.insert(
                "execution_waits",
                {
                    "wait_id": wait_id,
                    "execution_id": execution_id,
                    "attempt_id": attempt_id,
                    "generation": generation,
                    "checkpoint_id": checkpoint_id,
                    "kind": kind,
                    "request_ref": request_blob["ref"],
                    "request_hash": hashlib.sha256(request_bytes).hexdigest(),
                    "policy_snapshot_ref": policy_blob["ref"],
                    "status": "open",
                    "claim_generation": 0,
                    "claim_owner": None,
                    "claim_expires_at": None,
                    "answer_ref": None,
                    "outcome": None,
                    "created_at": now,
                    "expires_at": float(expires_at),
                    "resolved_at": None,
                    "updated_at": now,
                },
            )
        except Exception as exc:
            raise ExecutionConflict("wait_exists", f"wait already exists: {wait_id}") from exc
        for ref, name in ((request_blob["ref"], "request"), (policy_blob["ref"], "policy")):
            connection.insert(
                "execution_state_blob_refs",
                {
                    "execution_id": execution_id,
                    "ref": ref,
                    "name": name,
                    "reference_kind": "wait",
                    "reference_id": wait_id,
                    "created_at": now,
                },
                on_conflict="ignore",
            )
        self.executions._append_event(
            connection, execution_id=execution_id, execution_version=execution.status_version,
            kind="execution.wait.opened", payload={"wait_id": wait_id, "kind": kind, "expires_at": float(expires_at)}, created_at=now,
        )
        return wait_id

    def _decode_ref(self, execution_id: str, ref: str | None) -> Any:
        if not ref:
            return None
        value = self.executions.get_state_blob(execution_id, ref)
        if value is None:
            raise ExecutionConflict("wait_payload_missing", "wait payload reference is missing")
        try:
            return json.loads(bytes(value["payload"]).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ExecutionConflict("wait_payload_invalid", "wait payload is invalid") from exc

    @staticmethod
    def _invalid_answer(message: str) -> ExecutionConflict:
        return ExecutionConflict("invalid_wait_answer", message)

    @classmethod
    def _validate_choice(cls, value: Any, question: Mapping[str, Any], *, label: str) -> None:
        options = question.get("options", [])
        multi = question.get("multi", False)
        allow_custom = question.get("allow_custom", True)
        if not isinstance(options, list) or not all(isinstance(item, str) for item in options):
            raise cls._invalid_answer(f"{label} options are invalid")
        if type(multi) is not bool or type(allow_custom) is not bool:
            raise cls._invalid_answer(f"{label} selection policy is invalid")
        values = value if multi else [value]
        if multi and not isinstance(value, list):
            raise cls._invalid_answer(f"{label} must be a list")
        if not multi and not isinstance(value, str):
            raise cls._invalid_answer(f"{label} must be a string")
        if not all(isinstance(item, str) and item for item in values):
            raise cls._invalid_answer(f"{label} contains an invalid choice")
        if not allow_custom and any(item not in options for item in values):
            raise cls._invalid_answer(f"{label} contains a custom choice")

    @classmethod
    def _validate_form(cls, answer: Any, request: Mapping[str, Any]) -> None:
        schema = request.get("schema", {})
        if not isinstance(schema, Mapping) or not isinstance(answer, Mapping):
            raise cls._invalid_answer("form answer must match its schema")
        for name, value in answer.items():
            if name not in schema or not isinstance(name, str):
                raise cls._invalid_answer("form answer contains an unknown field")
            field = schema[name]
            if not isinstance(field, Mapping):
                raise cls._invalid_answer("form field schema is invalid")
            field_type = field.get("type")
            valid = {
                "string": isinstance(value, str),
                "integer": type(value) is int,
                "number": type(value) in {int, float},
                "boolean": type(value) is bool,
            }.get(field_type, False)
            if not valid:
                raise cls._invalid_answer(f"form field {name!r} has the wrong type")
            enum = field.get("enum")
            if enum is not None and (not isinstance(enum, list) or value not in enum):
                raise cls._invalid_answer(f"form field {name!r} is outside its enum")
        for name, field in schema.items():
            if isinstance(field, Mapping) and field.get("required") is True and name not in answer:
                raise cls._invalid_answer(f"required form field {name!r} is missing")

    @classmethod
    def _validate_policy(cls, *, kind: str, policy: Mapping[str, Any]) -> None:
        if policy.get("kind") is not None and policy.get("kind") != kind:
            raise cls._invalid_answer("wait policy kind does not match the request")
        if policy.get("version") != 1:
            raise cls._invalid_answer("wait policy version is invalid")
        fields = ("on_grant",) if kind == "system_access" else ("on_answer", "on_decline", "on_timeout")
        for field in fields:
            disposition = policy.get(field)
            if disposition is not None and disposition not in {"continue", "fail", "cancel"}:
                raise cls._invalid_answer(f"wait policy {field} is invalid")

    @classmethod
    def _validate_answer(
        cls, *, kind: str, request: Mapping[str, Any], policy: Mapping[str, Any], answer: Any,
    ) -> None:
        cls._validate_policy(kind=kind, policy=policy)
        if kind == "approval":
            if not isinstance(answer, Mapping) or set(answer) != {"answer", "scope"}:
                raise cls._invalid_answer("approval answer must contain answer and scope")
            if answer.get("answer") not in APPROVAL_ANSWERS:
                raise cls._invalid_answer("approval answer is not an explicit approval")
            allowed_scopes = policy.get("allowed_scopes", ["once"])
            if (
                not isinstance(allowed_scopes, (list, tuple, set, frozenset))
                or not all(isinstance(scope, str) and scope in _APPROVAL_SCOPES for scope in allowed_scopes)
                or answer.get("scope") not in allowed_scopes
            ):
                raise cls._invalid_answer("approval scope is not allowed by policy")
            return
        if kind == "ask":
            cls._validate_choice(answer, request, label="ask")
            return
        if kind == "confirm":
            if not (type(answer) is bool or (isinstance(answer, str) and answer.strip() in _CONFIRM_ANSWERS)):
                raise cls._invalid_answer("confirm answer is invalid")
            return
        if kind == "form":
            cls._validate_form(answer, request)
            return
        if kind == "ask_many":
            questions = request.get("questions")
            if not isinstance(questions, list) or not isinstance(answer, list) or len(answer) != len(questions):
                raise cls._invalid_answer("ask_many answer does not match its questions")
            for index, question in enumerate(questions):
                if not isinstance(question, Mapping):
                    raise cls._invalid_answer("ask_many question is invalid")
                cls._validate_choice(answer[index], question, label=f"ask_many[{index}]")
            return
        if kind == "secure_input":
            # What the person typed is never part of an answer: it goes to the
            # page or command alone (``POST /api/execution/wait/secure-input``).
            if answer != SECURE_INPUT_ANSWER:
                raise cls._invalid_answer("a protected form is filled in on its own form, not by an answer")
            return
        if kind == "system_access":
            raise cls._invalid_answer("system access waits cannot be answered")
        if kind == "human_takeover":
            if not isinstance(answer, Mapping):
                raise cls._invalid_answer("human_takeover answer must be an object")
            action = answer.get("action")
            if not isinstance(action, str) or action not in _HUMAN_TAKEOVER_ACTIONS:
                raise cls._invalid_answer("human_takeover action is invalid")
            if "note" in answer and answer["note"] is not None and not isinstance(answer["note"], str):
                raise cls._invalid_answer("human_takeover note must be a string")
            if "actor" in answer and answer["actor"] is not None and not isinstance(answer["actor"], str):
                raise cls._invalid_answer("human_takeover actor must be a string")
            return
        raise cls._invalid_answer("unsupported wait kind")

    def _record(self, row) -> WaitRecord:
        request = self._decode_ref(str(row["execution_id"]), str(row["request_ref"]))
        policy = self._decode_ref(str(row["execution_id"]), str(row["policy_snapshot_ref"]))
        answer = self._decode_ref(str(row["execution_id"]), row["answer_ref"])
        if not isinstance(request, Mapping) or not isinstance(policy, Mapping):
            raise ExecutionConflict("wait_payload_invalid", "wait request and policy must be objects")
        return WaitRecord(
            wait_id=str(row["wait_id"]), execution_id=str(row["execution_id"]),
            attempt_id=str(row["attempt_id"]), generation=int(row["generation"]),
            checkpoint_id=row["checkpoint_id"], kind=str(row["kind"]),
            request_ref=str(row["request_ref"]), request_hash=str(row["request_hash"]),
            policy_snapshot_ref=str(row["policy_snapshot_ref"]), status=WaitStatus(str(row["status"])),
            claim_generation=int(row["claim_generation"]), claim_owner=row["claim_owner"],
            claim_expires_at=float(row["claim_expires_at"]) if row["claim_expires_at"] is not None else None,
            answer_ref=row["answer_ref"], outcome=row["outcome"],
            created_at=float(row["created_at"]), expires_at=float(row["expires_at"]),
            resolved_at=float(row["resolved_at"]) if row["resolved_at"] is not None else None,
            updated_at=float(row["updated_at"]), request=dict(request), policy_snapshot=dict(policy), answer=answer,
        )

    def get_wait(self, wait_id: str) -> WaitRecord | None:
        with self.executions._connect() as connection:
            row = connection.get("execution_waits", wait_id)
        return self._record(row) if row is not None else None

    def list_open(self, *, session_id: str | None = None, execution_id: str | None = None) -> list[WaitRecord]:
        """Open waits, of executions in ``session_id`` or shown there: a
        foreground helper forked into another conversation asks in its
        caller's (``request["asked_in_session"]``)."""
        scope = {} if execution_id is None else {"execution_id": execution_id}
        with self.executions._connect() as connection:
            sessions: dict[str, Any] = {}

            def session_of(wait: Mapping[str, Any]) -> Any:
                key = wait["execution_id"]
                if key not in sessions:
                    execution = connection.get("executions", key)
                    sessions[key] = None if execution is None else execution["session_id"]
                return sessions[key]

            rows = connection.rows(
                "execution_waits", where=lambda wait: session_of(wait) is not None,
                order=("created_at", "wait_id"), status=["open", "claimed"], **scope,
            )
        records = [self._record(row) for row in rows]
        if session_id is None:
            return records
        return [record for record in records
                if sessions.get(record.execution_id) == session_id
                or record.request.get("asked_in_session") == session_id]

    def list_outcomes(self) -> list[WaitRecord]:
        """Return durable non-cancel outcomes for recovery scheduling."""
        with self.executions._connect() as connection:
            rows = connection.rows(
                "execution_waits", order=("resolved_at", "wait_id"), status=["resolved", "declined", "expired"],
            )
        return [self._record(row) for row in rows]

    def claim(self, wait_id: str, *, generation: int, owner_id: str, lease_ttl_seconds: float, now: float | None = None) -> bool:
        current = time.time() if now is None else float(now)
        if not owner_id or lease_ttl_seconds <= 0:
            raise ExecutionConflict("invalid_wait_claim", "owner and positive lease are required")
        with self.executions._transaction() as connection:
            row = connection.get("execution_waits", wait_id)
            if row is None:
                return False
            if row["status"] != WaitStatus.OPEN.value or int(row["claim_generation"]) != generation or (0 < float(row["expires_at"]) <= current):
                return False
            changed = connection.update(
                "execution_waits",
                {
                    "status": "claimed",
                    "claim_owner": owner_id,
                    "claim_expires_at": current + lease_ttl_seconds,
                    "updated_at": current,
                },
                wait_id=wait_id,
                status="open",
                claim_generation=generation,
            )
            return changed == 1

    def next_due(self) -> float | None:
        """The earliest time an open wait expires or a claim on one runs
        out: when the reconciler must look next, nothing else changing.
        An open system-access wait is due every
        ``SYSTEM_ACCESS_PROBE_SECONDS``: nothing tells of its grant."""
        found: float | None = None
        probe = time.time() + SYSTEM_ACCESS_PROBE_SECONDS
        for row in self.executions._connect().rows("execution_waits", status=["open", "claimed"]):
            times = [row["expires_at"] or 0]
            if row["kind"] == "system_access" and row["status"] == "open":
                times.append(probe)
            if row["status"] == "claimed":
                times.append(row["claim_expires_at"] or 0)
            for at in times:
                if at > 0 and (found is None or at < found):
                    found = float(at)
        return found

    def reclaim_expired_claims(self, *, now: float | None = None) -> int:
        current = time.time() if now is None else float(now)
        with self.executions._transaction() as connection:
            return connection.update(
                "execution_waits",
                self._reopened_claim(current),
                where=lambda wait: (
                    wait["claim_expires_at"] is not None
                    and wait["claim_expires_at"] <= current
                    and (wait["expires_at"] == 0 or wait["expires_at"] > current)
                ),
                status="claimed",
            )

    def reclaim_orphaned_claims(self, *, now: float | None = None) -> int:
        """Return claims whose original execution owner is no longer live.

        Startup fences stale attempts before invoking this method.  A claim is
        therefore retained only while its exact attempt/generation remains the
        current active owner with an unexpired owner lease.
        """
        current = time.time() if now is None else float(now)
        with self.executions._transaction() as connection:
            return connection.update(
                "execution_waits",
                self._reopened_claim(current),
                where=lambda wait: (
                    (wait["expires_at"] == 0 or wait["expires_at"] > current)
                    and not self._claim_owner_is_live(connection, wait)
                ),
                status="claimed",
            )

    @staticmethod
    def _reopened_claim(now: float) -> dict[str, Any]:
        return {
            "status": "open",
            "claim_generation": lambda wait: wait["claim_generation"] + 1,
            "claim_owner": None,
            "claim_expires_at": None,
            "updated_at": now,
        }

    @staticmethod
    def _claim_owner_is_live(connection, wait: Mapping[str, Any]) -> bool:
        attempt = connection.get("attempts", wait["attempt_id"])
        if (attempt is None or attempt["execution_id"] != wait["execution_id"]
                or attempt["generation"] != wait["generation"] or attempt["status"] != "active"):
            return False
        execution = connection.get("executions", attempt["execution_id"])
        return (
            execution is not None
            and execution["current_attempt_id"] == attempt["attempt_id"]
            and json.loads(execution["owner_lease_json"]).get("generation") == attempt["generation"]
        )

    def expire_due(self, *, now: float | None = None) -> int:
        current = time.time() if now is None else float(now)
        expired_items: list[tuple[str, str]] = []
        with self.executions._transaction() as connection:
            rows = connection.rows(
                "execution_waits", where=lambda wait: 0 < wait["expires_at"] <= current, status=["open", "claimed"],
            )
            for row in rows:
                connection.update(
                    "execution_waits",
                    {
                        "status": "expired",
                        "claim_owner": None,
                        "claim_expires_at": None,
                        "outcome": "timeout",
                        "resolved_at": current,
                        "updated_at": current,
                    },
                    wait_id=row["wait_id"],
                    status=["open", "claimed"],
                )
                execution = self.executions._require_execution(connection, row["execution_id"])
                self.executions._append_event(connection, execution_id=row["execution_id"], execution_version=execution.status_version, kind="execution.wait.expired", payload={"wait_id": row["wait_id"]}, created_at=current)
                expired_items.append((str(row["wait_id"]), str(row["execution_id"])))
        for wid, eid in expired_items:
            _clear_distributed_wait(wid)
            _notify_wait_change("expired", wid, eid)
        return len(expired_items)

    def cancel_execution(self, execution_id: str) -> int:
        with self.executions._transaction() as connection:
            wait_ids = [
                str(r["wait_id"])
                for r in connection.rows("execution_waits", execution_id=execution_id, status=["open", "claimed"])
                if r.get("wait_id")
            ]
            count = self.cancel_execution_in_transaction(connection, execution_id)
        if count > 0:
            for wid in wait_ids:
                _clear_distributed_wait(wid)
            _notify_wait_change("cancelled", "", execution_id)
        return count

    def cancel_execution_in_transaction(self, connection, execution_id: str) -> int:
        """Cancel unresolved waits in the caller's canonical transaction."""
        now = time.time()
        rows = connection.rows("execution_waits", execution_id=execution_id, status=["open", "claimed"])
        if not rows:
            return 0
        connection.update(
            "execution_waits",
            {
                "status": "cancelled",
                "claim_owner": None,
                "claim_expires_at": None,
                "outcome": "cancelled",
                "resolved_at": now,
                "updated_at": now,
            },
            execution_id=execution_id,
            status=["open", "claimed"],
        )
        execution = self.executions._require_execution(connection, execution_id)
        for row in rows:
            self.executions._append_event(
                connection, execution_id=execution_id,
                execution_version=execution.status_version,
                kind="execution.wait.cancelled", payload={"wait_id": row["wait_id"]},
                created_at=now,
            )
        return len(rows)

    def resolve_system_access(
        self, wait_id: str, *, report: Mapping[str, Any], owner_id: str,
    ) -> WaitRecord | None:
        """Resolve a system wait only after a fresh executor capability report."""
        capabilities = report.get("capabilities") if isinstance(report, Mapping) else None
        rows = {
            str(row.get("id")): row
            for row in (capabilities or ())
            if isinstance(row, Mapping) and row.get("id")
        }
        now = time.time()
        with self.executions._transaction() as connection:
            row = connection.get("execution_waits", wait_id)
            if row is None or row["kind"] != "system_access" or row["status"] != WaitStatus.OPEN.value:
                return None
            request = self._decode_ref(str(row["execution_id"]), str(row["request_ref"]))
            required = request.get("required_capabilities", []) if isinstance(request, Mapping) else []
            if not isinstance(required, list) or not required or any(
                rows.get(str(capability), {}).get("status") != "granted"
                or bool(rows.get(str(capability), {}).get("restart_required"))
                for capability in required
            ):
                return None
            execution = self.executions._require_execution(connection, row["execution_id"])
            if (
                execution.status is not ExecutionStatus.PAUSED
                or execution.current_attempt_id is not None
                or execution.checkpoint_head_id != row["checkpoint_id"]
                or execution.status in {
                    ExecutionStatus.CANCELLED, ExecutionStatus.COMPLETED,
                    ExecutionStatus.FAILED, ExecutionStatus.INTERRUPTED,
                }
            ):
                return None
            changed = connection.update(
                "execution_waits",
                {
                    "status": "resolved",
                    "claim_owner": owner_id,
                    "claim_expires_at": None,
                    "outcome": "granted",
                    "resolved_at": now,
                    "updated_at": now,
                },
                wait_id=wait_id,
                status="open",
            )
            if changed != 1:
                return None
            self.executions._append_event(
                connection, execution_id=execution.execution_id,
                execution_version=execution.status_version,
                kind="execution.wait.granted",
                payload={"wait_id": wait_id, "generation": int(row["claim_generation"]), "outcome": "granted"},
                created_at=now,
            )
        rec = self.get_wait(wait_id)
        if rec is not None:
            _clear_distributed_wait(rec.wait_id)
            _notify_wait_change("resolved", rec.wait_id, rec.execution_id)
        return rec

    def _enforce_quorum_before_answer(self, wait_id: str, *, actor: Mapping[str, Any]) -> None:
        from openprogram.state.abac_policy import get_abac_policy_engine
        from openprogram.state.session_collab import (
            get_session_collab_store,
            has_initialized_collab_store,
        )

        quorum: dict[str, Any] | None = None
        if has_initialized_collab_store():
            quorum = get_session_collab_store().get_quorum(wait_id)
            if quorum is not None and quorum.get("status") != "approved":
                raise PermissionError(
                    f"quorum_approval_required: wait {wait_id!r} requires "
                    f"{quorum['required_approvals']} distinct approvals (status={quorum['status']})"
                )

        abac = get_abac_policy_engine()
        if not abac.has_active_policies():
            return
        wrec = self.get_wait(wait_id)
        if wrec is None or wrec.kind not in {"approval", "confirm"}:
            return
        exec_rec = self.executions.get_execution(wrec.execution_id)
        ws = resolve_wait_workspace_id(wrec, exec_rec)
        req_doc = dict(wrec.request) if isinstance(wrec.request, Mapping) else {}
        action_name = str(req_doc.get("tool") or req_doc.get("action") or wrec.kind)
        try:
            dec = abac.evaluate(
                actor=resolve_wait_requester_actor(wrec, actor),
                action=action_name,
                resource=req_doc,
                workspace_id=ws,
            )
        except Exception:
            _log.debug("quorum ABAC pre-answer check failed for %s", wait_id, exc_info=True)
            return
        req_n = _extract_abac_quorum_min(dec)
        if req_n < 2:
            return
        if quorum is None:
            raise PermissionError(
                f"quorum_approval_required: ABAC policy requires {req_n} distinct approvals for wait {wait_id!r}"
            )
        distinct_approvals = {
            str(v.get("principal_id") or "")
            for v in (quorum.get("votes") or ())
            if isinstance(v, Mapping) and v.get("decision") == "approve" and str(v.get("principal_id") or "")
        }
        if (
            not bool(quorum.get("distinct_principals_only"))
            or int(quorum.get("required_approvals") or 0) < req_n
            or len(distinct_approvals) < req_n
        ):
            raise PermissionError(
                f"quorum_approval_required: quorum for wait {wait_id!r} does not satisfy ABAC minimum {req_n} distinct approvals"
            )

    def resolve_with_command(
        self,
        *, command_id: str, execution_id: str, expected_version: int,
        actor: Mapping[str, Any], kind: CommandKind, wait_id: str,
        generation: int, answer: Any = None,
        bypass_quorum_check: bool = False,
    ) -> tuple[ControlCommand, WaitRecord, bool]:
        if kind not in {CommandKind.WAIT_ANSWER, CommandKind.WAIT_DECLINE}:
            raise ExecutionConflict("invalid_wait_command", "unsupported wait command")
        if not wait_id or type(generation) is not int:
            raise ExecutionConflict("invalid_wait", "wait id and generation are required")
        if kind is CommandKind.WAIT_ANSWER and not bypass_quorum_check:
            self._enforce_quorum_before_answer(wait_id, actor=actor)
        payload: dict[str, Any] = {"wait_id": wait_id, "generation": generation}
        if kind is CommandKind.WAIT_ANSWER:
            payload["answer"] = answer
            answer_bytes = self._encode(answer, limit=_MAX_WAIT_ANSWER_BYTES, field="answer")
        else:
            if answer is not None:
                if not isinstance(answer, str):
                    raise ExecutionConflict("invalid_wait_answer", "decline reason must be a string")
                payload["reason"] = answer
            answer_bytes = self._encode(answer, limit=_MAX_WAIT_ANSWER_BYTES, field="decline reason") if answer is not None else None
        now = time.time()
        resolved_duplicate = False
        result_command: ControlCommand | None = None
        with self.executions._transaction() as connection:
            command, duplicate = self.executions._accept_command(
                connection, command_id=command_id, execution_id=execution_id,
                expected_version=expected_version, kind=kind, payload=payload, actor=actor,
            )
            row = connection.get("execution_waits", wait_id)
            if row is None or row["execution_id"] != execution_id:
                raise ExecutionConflict("wait_not_found", "wait does not belong to execution")
            if row["kind"] == "system_access":
                raise ExecutionConflict(
                    "invalid_wait_command",
                    "system access waits are resolved by the execution worker",
                )
            if duplicate:
                resolved_duplicate = True
                result_command = command
            else:
                if 0 < float(row["expires_at"]) <= now:
                    connection.update(
                        "execution_waits",
                        {
                            "status": "expired",
                            "outcome": "timeout",
                            "claim_owner": None,
                            "claim_expires_at": None,
                            "resolved_at": now,
                            "updated_at": now,
                        },
                        wait_id=wait_id,
                        status=["open", "claimed"],
                    )
                    result_command = self.executions._transition_command(connection, command_id, expected_status=CommandStatus.ACCEPTED, target=CommandStatus.REJECTED, result_version=expected_version, rejection_code="wait_expired")
                elif row["status"] != WaitStatus.OPEN.value or int(row["claim_generation"]) != generation:
                    raise ExecutionConflict("wait_generation", "wait is not open at this generation")
                else:
                    request_value = self._decode_ref(execution_id, str(row["request_ref"]))
                    policy_value = self._decode_ref(execution_id, str(row["policy_snapshot_ref"]))
                    if not isinstance(request_value, Mapping) or not isinstance(policy_value, Mapping):
                        raise ExecutionConflict("wait_payload_invalid", "wait request and policy must be objects")
                    if policy_value.get("mode") == "live" and not self._live_owner_valid(
                        connection, execution_id, row["attempt_id"], int(row["generation"]),
                    ):
                        raise ExecutionConflict("stale_live_owner", "live Workflow question owner has ended")
                    if kind is CommandKind.WAIT_ANSWER:
                        self._validate_answer(
                            kind=str(row["kind"]), request=request_value,
                            policy=policy_value, answer=answer,
                        )
                    else:
                        self._validate_policy(kind=str(row["kind"]), policy=policy_value)
                    self.executions._transition_command(connection, command_id, expected_status=CommandStatus.ACCEPTED, target=CommandStatus.APPLYING)
                    answer_ref = None
                    if answer_bytes is not None:
                        blob = self.executions._put_state_blob_in_transaction(connection, execution_id=execution_id, payload=answer_bytes, media_type="application/json", schema_version=1)
                        answer_ref = blob["ref"]
                        connection.insert(
                            "execution_state_blob_refs",
                            {
                                "execution_id": execution_id,
                                "ref": answer_ref,
                                "name": "answer",
                                "reference_kind": "wait",
                                "reference_id": wait_id,
                                "created_at": now,
                            },
                            on_conflict="ignore",
                        )
                    status = WaitStatus.RESOLVED if kind is CommandKind.WAIT_ANSWER else WaitStatus.DECLINED
                    outcome = "answered" if kind is CommandKind.WAIT_ANSWER else "declined"
                    connection.update(
                        "execution_waits",
                        {
                            "status": status.value,
                            "claim_owner": f"command:{command_id}",
                            "claim_expires_at": None,
                            "answer_ref": answer_ref,
                            "outcome": outcome,
                            "resolved_at": now,
                            "updated_at": now,
                        },
                        wait_id=wait_id,
                        status="open",
                        claim_generation=generation,
                    )
                    execution = self.executions._require_execution(connection, execution_id)
                    self.executions._append_event(connection, execution_id=execution_id, execution_version=execution.status_version, command_id=command_id, kind=f"execution.wait.{outcome}", payload={"wait_id": wait_id, "generation": generation, "outcome": outcome}, created_at=now)
                    result_command = self.executions._transition_command(connection, command_id, expected_status=CommandStatus.APPLYING, target=CommandStatus.APPLIED, result_version=execution.status_version, receipt={"wait_id": wait_id, "outcome": outcome})
        record = self.get_wait(wait_id)
        assert record is not None and result_command is not None
        if (
            record.kind == "approval"
            and _APPROVAL_WAIT_ON_RESOLVE is not None
            and record.status in {
                WaitStatus.RESOLVED,
                WaitStatus.DECLINED,
                WaitStatus.EXPIRED,
            }
        ):
            try:
                if record.status is WaitStatus.RESOLVED:
                    decision = "approve"
                elif record.status is WaitStatus.EXPIRED:
                    decision = "expired"
                else:
                    decision = "deny"
                _APPROVAL_WAIT_ON_RESOLVE(
                    wait_id,
                    decision=decision,
                    resolved_by=str(actor.get("principal_id") or actor.get("id") or "command"),
                )
            except Exception:
                _log.debug("approval escalation on_resolve failed for %s", wait_id, exc_info=True)
        if record.status in _TERMINAL_WAIT_STATUSES:
            _clear_distributed_wait(record.wait_id)
            _notify_wait_change(record.status.value, record.wait_id, record.execution_id)
        return result_command, record, resolved_duplicate


__all__ = [
    "DurableWaitStore",
    "WaitRecord",
    "WaitStatus",
    "register_approval_wait_hooks",
    "register_wait_change_listener",
    "unregister_wait_change_listener",
]
