"""Deterministic JSONL VCR cassettes for offline LLM, tool, and eval trajectory replay."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import hashlib
import json
import os

from openprogram.host._platform.filesystem import replace_file
from pathlib import Path
import re
import tempfile
from typing import Any, Literal

from openprogram.runtime.execution.trajectory import TrajectoryBundle, TrajectoryStep, measurement

_ISO_TS_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b")
_UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
_TMP_PATH_RE = re.compile(r"(?:/private)?(?:/tmp|/var/folders/[^\s\"']+)/[^\s\"']*")
_TOKEN_METRIC_KEY_RE = re.compile(
    r"^(?:tokens(?:_in|_out)?|(?:input|output|total|prompt|completion|cached|cache_read|cache_write|reasoning|max)_tokens|token(?:s)?_(?:count|limit|usage))$",
    re.IGNORECASE,
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?:api[_-]?key|secret|password|passwd|authorization|cookie|private[_-]?key|credential"
    r"|(?:access|refresh|id|auth|bearer|oauth|session|csrf|jwt|api)[_-]?token"
    r"|(?<![a-z0-9])token(?![a-z0-9]))",
    re.IGNORECASE,
)


def _is_sensitive_key(key: str) -> bool:
    ks = str(key or "")
    if _TOKEN_METRIC_KEY_RE.match(ks):
        return False
    return bool(_SENSITIVE_KEY_RE.search(ks))


class VCRMissError(KeyError):
    """Raised when no recorded cassette interaction matches the requested normalized key."""


@dataclass(frozen=True)
class VCRNormalizer:
    """Normalizes unstable timestamps, UUIDs, temporary paths, and secrets for reproducible cassettes."""

    normalize_timestamps: bool = True
    normalize_uuids: bool = True
    normalize_tmp_paths: bool = True
    redact_secrets: bool = True

    def _scrub_secrets(self, text: str) -> str:
        if not self.redact_secrets:
            return text
        from openprogram.state.secrets.removal import remove_secrets

        return remove_secrets(text)

    def normalize_str(self, text: str) -> str:
        out = self._scrub_secrets(text)
        if self.normalize_timestamps:
            out = _ISO_TS_RE.sub("<ISO_TS>", out)
        if self.normalize_uuids:
            out = _UUID_RE.sub("<UUID>", out)
        if self.normalize_tmp_paths:
            out = _TMP_PATH_RE.sub("<TMP_PATH>", out)
        return out

    def normalize(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.normalize_str(value)
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for k, v in sorted(value.items(), key=lambda item: str(item[0])):
                ks = str(k)
                if self.redact_secrets and _is_sensitive_key(ks):
                    out[ks] = "<REDACTED>"
                else:
                    out[ks] = self.normalize(v)
            return out
        if isinstance(value, (list, tuple)):
            return [self.normalize(item) for item in value]
        return value

    def sanitize_payload(self, value: Any) -> Any:
        """Scrub secrets while preserving exact non-secret timestamps/IDs in recorded responses."""
        if not self.redact_secrets:
            return value
        if isinstance(value, str):
            return self._scrub_secrets(value)
        if isinstance(value, dict):
            out: dict[str, Any] = {}
            for k, v in value.items():
                ks = str(k)
                if _is_sensitive_key(ks):
                    out[ks] = "<REDACTED>"
                else:
                    out[ks] = self.sanitize_payload(v)
            return out
        if isinstance(value, list):
            return [self.sanitize_payload(item) for item in value]
        if isinstance(value, tuple):
            return [self.sanitize_payload(item) for item in value]
        return value


class AgentVCRCassette:
    """JSONL cassette recording and replaying LLM calls, tool calls, and TrajectoryBundles."""

    def __init__(
        self,
        path: Path | str,
        *,
        mode: Literal["off", "record", "replay"] = "off",
        normalizer: VCRNormalizer | None = None,
    ) -> None:
        if mode not in {"off", "record", "replay"}:
            raise ValueError(f"unsupported VCR mode: {mode!r}")
        self.path = Path(path)
        self.mode = mode
        self.normalizer = normalizer or VCRNormalizer()
        self._records: list[dict[str, Any]] = []
        self._replay_queues: dict[tuple[str, str], deque[Any]] = defaultdict(deque)
        self._loaded = False
        if self.mode == "replay" and self.path.is_file():
            self.load()

    def _compute_key(self, kind: str, request: Any) -> tuple[str, Any]:
        norm_req = self.normalizer.normalize(request)
        encoded = json.dumps(norm_req, sort_keys=True, ensure_ascii=False, default=str, separators=(",", ":"))
        digest = hashlib.sha256(f"{kind}:{encoded}".encode("utf-8")).hexdigest()[:24]
        return digest, norm_req

    def load(self) -> int:
        self._records.clear()
        self._replay_queues.clear()
        if not self.path.is_file():
            self._loaded = True
            return 0
        for line in self.path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            rec = json.loads(stripped)
            if not isinstance(rec, dict):
                continue
            self._records.append(rec)
            kind = str(rec.get("kind") or "")
            key = str(rec.get("key") or "")
            self._replay_queues[(kind, key)].append(rec.get("response"))
        self._loaded = True
        return len(self._records)

    def save(self) -> Path:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lines = [json.dumps(r, ensure_ascii=False, separators=(",", ":"), default=str) for r in self._records]
        payload = "\n".join(lines) + ("\n" if lines else "")
        fd, tmp_name = tempfile.mkstemp(prefix=f"{self.path.stem}.", suffix=".tmp", dir=str(self.path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            replace_file(tmp_path, self.path)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        return self.path

    def record_interaction(self, kind: str, request: Any, response: Any) -> str:
        digest, norm_req = self._compute_key(kind, request)
        sanitized_resp = self.normalizer.sanitize_payload(response)
        self._records.append({
            "kind": str(kind),
            "key": digest,
            "request": norm_req,
            "response": sanitized_resp,
        })
        return digest

    def replay_interaction(self, kind: str, request: Any) -> Any:
        if not self._loaded and self.path.is_file():
            self.load()
        digest, _ = self._compute_key(kind, request)
        q = self._replay_queues.get((str(kind), digest))
        if not q:
            raise VCRMissError(f"VCR replay miss for {kind} key={digest}")
        return q.popleft()

    def record_trajectory(self, execution_id: str, bundle: TrajectoryBundle) -> str:
        return self.record_interaction("trajectory", {"execution_id": str(execution_id)}, bundle.to_dict())

    def replay_trajectory(self, execution_id: str) -> TrajectoryBundle:
        raw = self.replay_interaction("trajectory", {"execution_id": str(execution_id)})
        if not isinstance(raw, dict):
            raise VCRMissError(f"invalid trajectory cassette payload for {execution_id}")
        steps = tuple(
            TrajectoryStep(
                index=int(s.get("index", idx)),
                kind=str(s.get("kind") or "event"),
                timestamp=float(s.get("timestamp") or 0.0),
                name=str(s.get("name") or ""),
                input_data=s.get("input_data"),
                output_data=s.get("output_data"),
                status=str(s.get("status") or "completed"),
                tokens_in=int(s.get("tokens_in") or 0),
                tokens_out=int(s.get("tokens_out") or 0),
                cost_usd=float(s.get("cost_usd") or 0.0),
                metadata=dict(s.get("metadata") or {}),
            )
            for idx, s in enumerate(raw.get("steps") or ())
            if isinstance(s, dict)
        )
        cost = measurement(raw.get("total_cost_usd"))
        metadata = dict(raw.get("metadata") or {})
        if cost is None:
            metadata["cost_observed"] = False
        return TrajectoryBundle(
            execution_id=str(raw.get("execution_id") or execution_id),
            session_id=str(raw.get("session_id") or ""),
            status=str(raw.get("status") or "unknown"),
            created_at=float(raw.get("created_at") or 0.0),
            steps=steps,
            total_tokens_in=int(raw.get("total_tokens_in") or 0),
            total_tokens_out=int(raw.get("total_tokens_out") or 0),
            total_cost_usd=cost or 0.0,
            checkpoints=tuple(c for c in (raw.get("checkpoints") or ()) if isinstance(c, dict)),
            metadata=metadata,
            schema_version=str(raw.get("schema_version") or "openprogram.trajectory.v1"),
        )


def capture_execution_to_cassette(
    store: Any,
    execution_id: str,
    cassette_path: Path | str,
    *,
    normalizer: VCRNormalizer | None = None,
    include_audit: bool = False,
) -> dict[str, Any]:
    """Export and redact a production execution trajectory into a deterministic VCR cassette."""
    from openprogram.runtime.execution.trajectory import export_execution_trajectory

    bundle = export_execution_trajectory(store, execution_id, include_audit=include_audit)
    cassette = AgentVCRCassette(
        cassette_path,
        mode="record",
        normalizer=normalizer or VCRNormalizer(redact_secrets=True),
    )
    cassette.record_trajectory(execution_id, bundle)
    saved_path = cassette.save()
    return {
        "execution_id": execution_id,
        "cassette_path": str(saved_path),
        "records": len(cassette._records),
        "steps": len(bundle.steps),
    }


__all__ = ["AgentVCRCassette", "VCRMissError", "VCRNormalizer", "capture_execution_to_cassette"]
