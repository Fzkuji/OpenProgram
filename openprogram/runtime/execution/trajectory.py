"""Structured trajectory export from durable execution, effect, and checkpoint logs."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
import hashlib
import json
import math
import re
import sys
from typing import Any, Mapping


_SECRET_KEY_PARTS = frozenset({
    "apikey",
    "auth",
    "authorization",
    "cookie",
    "credential",
    "env",
    "key",
    "passwd",
    "password",
    "private",
    "pwd",
    "secret",
    "token",
})
_NON_SECRET_KEYS = frozenset({"idempotency_key"})
_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|$)|[A-Z]?[a-z]+|\d+")
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9\-._~+/]+=*", re.IGNORECASE)
_URL_PASS_RE = re.compile(r"([a-zA-Z][a-zA-Z0-9+.-]*://[^\s:/@]+:)[^\s/@]+(@)")
_PREFIX_SECRET_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{12,}|(?:sk|pk)_(?:live|test)_[A-Za-z0-9]{10,}|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,})\b"
)
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
)


def _scrub_string_secrets(text: str) -> str:
    scrubbed = _PEM_RE.sub("[REDACTED PRIVATE KEY]", text)
    scrubbed = _BEARER_RE.sub(r"\1[REDACTED]", scrubbed)
    scrubbed = _URL_PASS_RE.sub(r"\1[REDACTED]\2", scrubbed)
    scrubbed = _PREFIX_SECRET_RE.sub("[REDACTED]", scrubbed)
    from openprogram.state.secrets.removal import found_removed
    return found_removed(scrubbed, "[REDACTED]")


def _is_secret_key(key: str) -> bool:
    if not key:
        return False
    normalized = key.strip().lower().replace("-", "_")
    if normalized in _NON_SECRET_KEYS:
        return False
    parts = [
        tok.lower()
        for seg in re.split(r"[^A-Za-z0-9]+", key)
        if seg
        for tok in _CAMEL_RE.findall(seg)
    ]
    if not parts:
        return False
    joined = "".join(parts)
    return joined in _SECRET_KEY_PARTS or bool(set(parts) & _SECRET_KEY_PARTS)


def redact_secrets(value: Any, *, key: str = "") -> Any:
    """Redact secret-bearing keys and string secret patterns recursively."""
    if _is_secret_key(key):
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        return {
            "redacted": True,
            "sha256": hashlib.sha256(encoded).hexdigest(),
            "bytes": len(encoded),
        }
    if isinstance(value, Mapping):
        return {str(k): redact_secrets(v, key=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_secrets(item, key=key) for item in value]
    if isinstance(value, tuple):
        return [redact_secrets(item, key=key) for item in value]
    if isinstance(value, str):
        return _scrub_string_secrets(value)
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return _scrub_string_secrets(str(value))


@dataclass(frozen=True)
class TrajectoryStep:
    index: int
    kind: str
    timestamp: float
    name: str
    input_data: Any = None
    output_data: Any = None
    status: str = "completed"
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "kind": self.kind,
            "timestamp": self.timestamp,
            "name": self.name,
            "input_data": self.input_data,
            "output_data": self.output_data,
            "status": self.status,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": self.cost_usd,
            "metadata": self.metadata,
        }


@dataclass(frozen=True)
class TrajectoryBundle:
    execution_id: str
    session_id: str
    status: str
    created_at: float
    steps: tuple[TrajectoryStep, ...]
    total_tokens_in: int = 0
    total_tokens_out: int = 0
    total_cost_usd: float = 0.0
    checkpoints: tuple[dict[str, Any], ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)
    schema_version: str = "openprogram.trajectory.v1"

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "execution_id": self.execution_id,
            "session_id": self.session_id,
            "status": self.status,
            "created_at": self.created_at,
            "total_tokens_in": self.total_tokens_in,
            "total_tokens_out": self.total_tokens_out,
            "total_cost_usd": round(self.total_cost_usd, 8),
            "checkpoints": list(self.checkpoints),
            "metadata": self.metadata,
            "steps": [step.to_dict() for step in self.steps],
        }

    def to_jsonl(self) -> str:
        header = {
            "record_type": "trajectory_header",
            "schema_version": self.schema_version,
            "execution_id": self.execution_id,
            "session_id": self.session_id,
            "status": self.status,
            "created_at": self.created_at,
            "total_tokens_in": self.total_tokens_in,
            "total_tokens_out": self.total_tokens_out,
            "total_cost_usd": round(self.total_cost_usd, 8),
        }
        lines = [json.dumps(header, ensure_ascii=False, default=str)]
        for step in self.steps:
            lines.append(
                json.dumps(
                    {"record_type": "trajectory_step", **step.to_dict()},
                    ensure_ascii=False,
                    default=str,
                )
            )
        return "\n".join(lines) + "\n"

    def to_openai_eval_messages(self) -> list[dict[str, Any]]:
        """Convert steps into standard chat-eval message dictionaries."""
        messages: list[dict[str, Any]] = []
        for step in self.steps:
            if step.kind in {"effect", "tool"}:
                messages.append({
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"call_{step.index}",
                            "type": "function",
                            "function": {
                                "name": step.name,
                                "arguments": json.dumps(step.input_data or {}, ensure_ascii=False, default=str),
                            },
                        }
                    ],
                })
                messages.append({
                    "role": "tool",
                    "tool_call_id": f"call_{step.index}",
                    "name": step.name,
                    "content": json.dumps(step.output_data, ensure_ascii=False, default=str)
                    if not isinstance(step.output_data, str)
                    else step.output_data,
                })
            elif step.kind in {"model", "turn", "event"}:
                if step.input_data is not None:
                    messages.append({
                        "role": "user",
                        "content": json.dumps(step.input_data, ensure_ascii=False, default=str)
                        if not isinstance(step.input_data, str)
                        else step.input_data,
                    })
                if step.output_data is not None:
                    messages.append({
                        "role": "assistant",
                        "content": json.dumps(step.output_data, ensure_ascii=False, default=str)
                        if not isinstance(step.output_data, str)
                        else step.output_data,
                    })
        return messages


def _decode_json_field(raw: Any, default: Any) -> Any:
    if raw is None:
        return default
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError:
            return default
    return default


def measurement(value: Any) -> float | None:
    """Return a finite non-negative observation, never coerce missing data to zero."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not 0 <= value <= sys.float_info.max:
        return None
    return float(value)


def export_execution_trajectory(
    store: Any,
    execution_id: str,
    *,
    include_audit: bool = True,
) -> TrajectoryBundle:
    """Export an execution's durable records and live events into a redacted :class:`TrajectoryBundle`."""
    execution = store.get_execution(execution_id)
    if execution is None:
        raise KeyError(f"unknown execution: {execution_id}")

    replay = store.read_event_replay(execution_id, after_sequence=0)
    with closing(store._connect()) as conn, store.tables.lock:
        effect_rows = conn.rows(
            "effects",
            execution_id=execution_id,
            order=("created_at", "effect_id"),
        )
        checkpoint_rows = conn.rows(
            "checkpoints",
            execution_id=execution_id,
            order=("created_at", "checkpoint_id"),
        )
        audit_rows = (
            conn.rows(
                "execution_audit_events",
                execution_id=execution_id,
                order="sequence",
            )
            if include_audit
            else []
        )

    raw_items: list[tuple[float, int, dict[str, Any]]] = []
    cost_observed = False
    unpriced_usage = False

    def charge(record: Mapping[str, Any]) -> float:
        nonlocal cost_observed, unpriced_usage
        value = measurement(record.get("cost_usd"))
        if value is not None:
            cost_observed = True
            return value
        if "cost_usd" in record or record.get("tokens_in") or record.get("tokens_out"):
            unpriced_usage = True
        return 0.0

    order_seq = 0
    for row in effect_rows:
        raw_meta = _decode_json_field(row.get("metadata_json"), {})
        raw_receipt = _decode_json_field(row.get("receipt_json"), {})
        meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {"value": raw_meta}
        receipt: Mapping[str, Any] = raw_receipt if isinstance(raw_receipt, Mapping) else {"value": raw_receipt}
        ts = float(row.get("updated_at") or row.get("created_at") or 0.0)
        raw_items.append((
            ts,
            order_seq,
            {
                "kind": "effect",
                "timestamp": ts,
                "name": str(row.get("action_id") or row.get("effect_id") or "effect"),
                "input_data": redact_secrets(meta.get("input", meta)),
                "output_data": redact_secrets(receipt.get("output", receipt)),
                "status": str(row.get("status") or "planned"),
                "tokens_in": int(meta.get("tokens_in") or 0),
                "tokens_out": int(meta.get("tokens_out") or 0),
                "cost_usd": charge(meta),
                "metadata": redact_secrets({
                    "effect_id": row.get("effect_id"),
                    "classification": row.get("classification"),
                    "idempotency_key": row.get("idempotency_key"),
                }),
            },
        ))
        order_seq += 1

    for ev in replay.events:
        payload = dict(ev.payload or {})
        ts = float(ev.created_at or 0.0)
        raw_items.append((
            ts,
            order_seq,
            {
                "kind": "event",
                "timestamp": ts,
                "name": str(ev.kind),
                "input_data": redact_secrets(payload.get("input")),
                "output_data": redact_secrets(payload.get("output") if "output" in payload else payload),
                "status": "completed",
                "tokens_in": int(payload.get("tokens_in") or 0),
                "tokens_out": int(payload.get("tokens_out") or 0),
                "cost_usd": charge(payload),
                "metadata": {"sequence": ev.sequence, "execution_sequence": ev.execution_sequence},
            },
        ))
        order_seq += 1

    for row in audit_rows:
        raw_audit = (
            row.get("redacted_payload_json")
            if "redacted_payload_json" in row and row.get("redacted_payload_json") is not None
            else row.get("payload_json")
        )
        payload = _decode_json_field(raw_audit, {})
        ts = float(row.get("created_at") or 0.0)
        raw_items.append((
            ts,
            order_seq,
            {
                "kind": "audit",
                "timestamp": ts,
                "name": str(row.get("action") or "audit"),
                "input_data": None,
                "output_data": redact_secrets(payload),
                "status": str(row.get("result") or "allowed"),
                "tokens_in": 0,
                "tokens_out": 0,
                "cost_usd": 0.0,
                "metadata": {"surface": row.get("surface"), "sequence": row.get("sequence")},
            },
        ))
        order_seq += 1

    raw_items.sort(key=lambda pair: (pair[0], pair[1]))
    steps: list[TrajectoryStep] = []
    tot_in = 0
    tot_out = 0
    tot_cost = 0.0
    for idx, (_ts, _ord, data) in enumerate(raw_items):
        step = TrajectoryStep(index=idx, **data)
        steps.append(step)
        tot_in += step.tokens_in
        tot_out += step.tokens_out
        tot_cost += step.cost_usd

    checkpoints = tuple(
        {
            "checkpoint_id": row.get("checkpoint_id"),
            "attempt_id": row.get("attempt_id"),
            "revision_id": row.get("revision_id"),
            "status_version": row.get("status_version"),
            "created_at": row.get("created_at"),
        }
        for row in checkpoint_rows
    )
    exec_dict = execution.to_dict() if hasattr(execution, "to_dict") else dict(execution)
    metadata = {
        "revision_id": exec_dict.get("revision_id"),
        "cost_observed": cost_observed and not unpriced_usage,
    }
    created = exec_dict.get("created_at")
    terminal = exec_dict.get("terminal_at")
    if created is not None and terminal is not None:
        elapsed = (float(terminal) - float(created)) * 1000
        if math.isfinite(elapsed) and elapsed >= 0:
            metadata["duration_ms"] = elapsed
    return TrajectoryBundle(
        execution_id=execution_id,
        session_id=str(exec_dict.get("session_id") or ""),
        status=str(exec_dict.get("status", "") if isinstance(exec_dict.get("status"), str) else getattr(execution.status, "value", "")),
        created_at=float(exec_dict.get("created_at") or 0.0),
        steps=tuple(steps),
        total_tokens_in=tot_in,
        total_tokens_out=tot_out,
        total_cost_usd=round(tot_cost, 8),
        checkpoints=checkpoints,
        metadata=metadata,
    )


__all__ = [
    "TrajectoryBundle",
    "TrajectoryStep",
    "export_execution_trajectory",
    "redact_secrets",
]
