"""Tenant-scoped exact & semantic LLM gateway response cache with Cache-Control and cost-savings telemetry."""
from __future__ import annotations

from array import array
from collections import OrderedDict
import copy
from dataclasses import dataclass
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable, Literal, Mapping, Sequence
import uuid
import weakref

_log = logging.getLogger(__name__)
_CACHE_KV_NS = "gateway_response_cache"
_LIVE_CACHES_LOCK = threading.RLock()
_LIVE_CACHES: weakref.WeakSet[Any] = weakref.WeakSet()
_KG_HOOK_REGISTERED = False


def _invalidate_live_caches_for_workspace(workspace_id: str, _reason: str = "") -> None:
    with _LIVE_CACHES_LOCK:
        instances = list(_LIVE_CACHES)
    for cache_inst in instances:
        try:
            cache_inst.invalidate_workspace(workspace_id)
        except Exception:
            _log.debug("response cache invalidation callback failed for %s", workspace_id, exc_info=True)


def _ensure_kg_invalidation_hook() -> None:
    global _KG_HOOK_REGISTERED
    with _LIVE_CACHES_LOCK:
        if _KG_HOOK_REGISTERED:
            return
        try:
            from openprogram.state.memory.knowledge_graph import register_kg_mutation_hook

            register_kg_mutation_hook("gateway_response_cache", _invalidate_live_caches_for_workspace)
            _KG_HOOK_REGISTERED = True
        except Exception:
            _log.debug("deferring KG mutation hook registration for GatewayResponseCache", exc_info=True)


@dataclass(frozen=True)
class CacheLookupResult:
    """Result returned from :meth:`GatewayResponseCache.lookup`."""

    hit: bool
    kind: Literal["exact", "semantic", "miss", "bypass"]
    payload: dict[str, Any] | None
    similarity: float = 0.0
    saved_cost_usd: float = 0.0
    cache_key: str = ""

    @property
    def header_value(self) -> str:
        if self.kind == "exact":
            return "HIT"
        if self.kind == "semantic":
            return "SEMANTIC-HIT"
        if self.kind == "bypass":
            return "BYPASS"
        return "MISS"


def parse_cache_control(header: str | None) -> dict[str, Any]:
    """Parse HTTP ``Cache-Control`` directives relevant to inference caching."""
    no_cache = False
    no_store = False
    max_age: int | None = None
    if isinstance(header, str) and header.strip():
        for raw_part in header.split(","):
            token = raw_part.strip().lower()
            if not token:
                continue
            if token == "no-cache":
                no_cache = True
            elif token == "no-store":
                no_store = True
            elif token.startswith("max-age="):
                raw_age = token.split("=", 1)[1].strip().strip('"')
                if raw_age.isdigit():
                    max_age = max(0, int(raw_age))
    return {"no_cache": no_cache, "no_store": no_store, "max_age": max_age}


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for x, y in zip(a, b):
        fx = float(x)
        fy = float(y)
        dot += fx * fy
        norm_a += fx * fx
        norm_b += fy * fy
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


def _quantize_int8(vec: Sequence[float]) -> tuple[bytes, float]:
    """Quantize a float vector to signed int8 bytes + scale factor."""
    floats = [float(x) for x in vec]
    if not floats:
        return b"", 0.0
    max_abs = max(abs(v) for v in floats)
    if not math.isfinite(max_abs) or max_abs <= 0.0:
        return array("b", [0] * len(floats)).tobytes(), 0.0
    scale = max_abs / 127.0
    q = array("b", (max(-127, min(127, int(round(v / scale)))) for v in floats))
    return q.tobytes(), scale


def _dequantize_cosine(query_vec: Sequence[float], q_bytes: bytes, scale: float) -> float:
    """Compute cosine similarity between a float query vector and a stored int8 vector."""
    if not q_bytes or scale <= 0.0 or len(q_bytes) != len(query_vec):
        return 0.0
    arr = array("b")
    arr.frombytes(q_bytes)
    return _cosine_similarity(query_vec, [float(q) * scale for q in arr])


def _partition_digest(partition: tuple[str, ...]) -> str:
    raw = json.dumps(list(partition), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def _split_replay_text(text: str, chunk_size: int) -> list[str]:
    if not text:
        return []
    step = max(1, int(chunk_size))
    return [text[i : i + step] for i in range(0, len(text), step)]


def _replay_sse(data: Any, *, event: str | None = None) -> bytes:
    body = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    if event:
        return f"event: {event}\ndata: {body}\n\n".encode("utf-8")
    return f"data: {body}\n\n".encode("utf-8")


def stream_replay_chunks(
    endpoint: str,
    payload: Mapping[str, Any],
    *,
    chunk_size: int = 32,
    include_usage: bool = False,
) -> list[bytes]:
    """Convert a cached canonical gateway response JSON into compliant SSE chunks."""
    frames: list[bytes] = []
    if endpoint == "/v1/chat/completions":
        cid = str(payload.get("id") or f"chatcmpl-{uuid.uuid4().hex}")
        created = int(payload.get("created") or time.time())
        model = str(payload.get("model") or "main")
        choices = payload.get("choices") if isinstance(payload.get("choices"), list) else []
        choice0 = choices[0] if choices and isinstance(choices[0], dict) else {}
        msg = choice0.get("message") if isinstance(choice0.get("message"), dict) else {}
        content = str(msg.get("content") or "")
        tool_calls = msg.get("tool_calls") if isinstance(msg.get("tool_calls"), list) else []
        finish_reason = str(choice0.get("finish_reason") or "stop")

        def _chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
            return {
                "id": cid,
                "object": "chat.completion.chunk",
                "created": created,
                "model": model,
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }

        frames.append(_replay_sse(_chunk({"role": "assistant", "content": ""})))
        for piece in _split_replay_text(content, chunk_size):
            frames.append(_replay_sse(_chunk({"content": piece})))
        for idx, tc in enumerate(tool_calls):
            if isinstance(tc, dict):
                frames.append(_replay_sse(_chunk({"tool_calls": [{"index": idx, **tc}]})))
        frames.append(_replay_sse(_chunk({}, finish_reason)))
        if include_usage and isinstance(payload.get("usage"), dict):
            frames.append(
                _replay_sse(
                    {
                        "id": cid,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model,
                        "choices": [],
                        "usage": dict(payload["usage"]),
                    }
                )
            )
        frames.append(_replay_sse("[DONE]"))
        return frames

    if endpoint == "/v1/responses":
        rid = str(payload.get("id") or f"resp_{uuid.uuid4().hex}")
        created_at = int(payload.get("created_at") or time.time())
        model = str(payload.get("model") or "main")
        item_id = f"msg_{rid}"
        text = str(payload.get("output_text") or "")
        if not text and isinstance(payload.get("output"), list):
            parts: list[str] = []
            for item in payload["output"]:
                if isinstance(item, dict) and isinstance(item.get("content"), list):
                    for part in item["content"]:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            parts.append(part["text"])
            text = "".join(parts)
        in_progress = {
            "id": rid,
            "object": "response",
            "created_at": created_at,
            "model": model,
            "status": "in_progress",
            "output_text": "",
            "output": [],
        }
        frames.append(_replay_sse({"type": "response.created", "response": in_progress}, event="response.created"))
        frames.append(
            _replay_sse({"type": "response.in_progress", "response": in_progress}, event="response.in_progress")
        )
        frames.append(
            _replay_sse(
                {
                    "type": "response.output_item.added",
                    "output_index": 0,
                    "item": {
                        "id": item_id,
                        "type": "message",
                        "status": "in_progress",
                        "role": "assistant",
                        "content": [],
                    },
                },
                event="response.output_item.added",
            )
        )
        frames.append(
            _replay_sse(
                {
                    "type": "response.content_part.added",
                    "item_id": item_id,
                    "output_index": 0,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": "", "annotations": []},
                },
                event="response.content_part.added",
            )
        )
        for piece in _split_replay_text(text, chunk_size):
            frames.append(
                _replay_sse(
                    {
                        "type": "response.output_text.delta",
                        "item_id": item_id,
                        "output_index": 0,
                        "content_index": 0,
                        "delta": piece,
                    },
                    event="response.output_text.delta",
                )
            )
        frames.append(
            _replay_sse(
                {
                    "type": "response.output_text.done",
                    "item_id": item_id,
                    "output_index": 0,
                    "content_index": 0,
                    "text": text,
                },
                event="response.output_text.done",
            )
        )
        frames.append(
            _replay_sse(
                {
                    "type": "response.content_part.done",
                    "item_id": item_id,
                    "output_index": 0,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": text, "annotations": []},
                },
                event="response.content_part.done",
            )
        )
        frames.append(
            _replay_sse(
                {
                    "type": "response.output_item.done",
                    "output_index": 0,
                    "item": {
                        "id": item_id,
                        "type": "message",
                        "status": "completed",
                        "role": "assistant",
                        "content": [{"type": "output_text", "text": text, "annotations": []}],
                    },
                },
                event="response.output_item.done",
            )
        )
        frames.append(
            _replay_sse({"type": "response.completed", "response": dict(payload)}, event="response.completed")
        )
        return frames

    if endpoint == "/v1/messages":
        mid = str(payload.get("id") or f"msg_{uuid.uuid4().hex}")
        model = str(payload.get("model") or "main")
        stop_reason = str(payload.get("stop_reason") or "end_turn")
        usage_obj = dict(payload.get("usage") or {"input_tokens": 0, "output_tokens": 0})
        text_parts: list[str] = []
        for blk in payload.get("content") or ():
            if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                text_parts.append(blk["text"])
        full_text = "".join(text_parts)
        frames.append(
            _replay_sse(
                {
                    "type": "message_start",
                    "message": {
                        "id": mid,
                        "type": "message",
                        "role": "assistant",
                        "model": model,
                        "content": [],
                        "stop_reason": None,
                        "stop_sequence": None,
                        "usage": {"input_tokens": int(usage_obj.get("input_tokens") or 0), "output_tokens": 0},
                    },
                },
                event="message_start",
            )
        )
        frames.append(
            _replay_sse(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": ""},
                },
                event="content_block_start",
            )
        )
        for piece in _split_replay_text(full_text, chunk_size):
            frames.append(
                _replay_sse(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": piece},
                    },
                    event="content_block_delta",
                )
            )
        frames.append(_replay_sse({"type": "content_block_stop", "index": 0}, event="content_block_stop"))
        frames.append(
            _replay_sse(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": stop_reason, "stop_sequence": None},
                    "usage": usage_obj,
                },
                event="message_delta",
            )
        )
        frames.append(_replay_sse({"type": "message_stop"}, event="message_stop"))
        return frames

    raise ValueError(f"unsupported streaming cache replay endpoint: {endpoint!r}")


def _extra_digest(extra_key: Mapping[str, Any] | None) -> str:
    raw = json.dumps(
        dict(extra_key) if isinstance(extra_key, Mapping) else {},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _canonical_cache_key(
    *,
    org_id: str | None,
    workspace_id: str,
    endpoint: str,
    model: str,
    prompt_text: str,
    extra_key: Mapping[str, Any] | None = None,
    principal_scope: str | None = None,
    policy_epoch: str | None = None,
    cache_epoch: int = 0,
) -> str:
    payload = {
        "org_id": str(org_id or ""),
        "workspace_id": workspace_id,
        "principal_scope": str(principal_scope or ""),
        "policy_epoch": str(policy_epoch or ""),
        "cache_epoch": int(cache_epoch),
        "endpoint": endpoint,
        "model": model,
        "prompt": prompt_text,
        "extra": dict(extra_key) if isinstance(extra_key, Mapping) else {},
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class GatewayResponseCache:
    """Tenant-isolated bounded LRU + optional shared KV response cache with semantic similarity fallback."""

    def __init__(
        self,
        *,
        enabled: bool | None = None,
        max_entries: int = 512,
        max_persistent_entries: int = 5000,
        default_ttl_s: float = 300.0,
        semantic_threshold: float = 0.92,
        adapter: Any | None = None,
        embed_fn: Callable[[str], Sequence[float]] | None = None,
        clock: Callable[[], float] = time.time,
        persist_path: Path | str | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._enabled_override = enabled
        self._max_entries = max(1, int(max_entries))
        self._max_persistent_entries = max(1, int(max_persistent_entries))
        self._default_ttl_s = max(1.0, float(default_ttl_s))
        self._semantic_threshold = max(0.0, min(1.0, float(semantic_threshold)))
        self._adapter = adapter
        self._embed_fn = embed_fn
        self._clock = clock
        self._entries: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self._epochs: dict[str, int] = {}
        self._metrics: dict[str, dict[str, float | int]] = {}
        self._persist_path_override = Path(persist_path) if persist_path is not None else None
        self._db: sqlite3.Connection | None = None
        self._db_pid: int | None = None
        with _LIVE_CACHES_LOCK:
            _LIVE_CACHES.add(self)
        _ensure_kg_invalidation_hook()

    def _effective_persist_path(self) -> Path | None:
        if self._persist_path_override is not None:
            return self._persist_path_override
        if os.environ.get("OPENPROGRAM_RESPONSE_CACHE_PERSIST", "").strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            from openprogram.state.paths import get_state_dir

            return get_state_dir() / "cache" / "gateway_response_cache.sqlite"
        return None

    def _get_db_locked(self) -> sqlite3.Connection | None:
        path = self._effective_persist_path()
        if path is None:
            return None
        pid = os.getpid()
        if self._db is not None and self._db_pid == pid:
            return self._db
        if self._db is not None:
            try:
                self._db.close()
            except Exception:
                _log.debug("closing stale sqlite response cache handle failed", exc_info=True)
            self._db = None
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS response_cache_entries (
                cache_key TEXT PRIMARY KEY,
                partition_hash TEXT NOT NULL,
                partition_json TEXT NOT NULL,
                workspace_id TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                q_vec BLOB,
                q_scale REAL,
                created_at REAL NOT NULL,
                ttl_s REAL NOT NULL,
                unit_cost_usd REAL NOT NULL DEFAULT 0.0
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_rc_partition_created ON response_cache_entries(partition_hash, created_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_rc_workspace ON response_cache_entries(workspace_id)"
        )
        conn.commit()
        self._db = conn
        self._db_pid = pid
        return conn

    def close(self) -> None:
        with self._lock:
            if self._db is not None:
                try:
                    self._db.close()
                finally:
                    self._db = None
                    self._db_pid = None

    @property
    def enabled(self) -> bool:
        if self._enabled_override is not None:
            return bool(self._enabled_override)
        return os.environ.get("OPENPROGRAM_RESPONSE_CACHE", "").strip() in {"1", "true", "yes", "on"}

    def set_enabled(self, enabled: bool | None) -> None:
        with self._lock:
            self._enabled_override = enabled

    def set_adapter(self, adapter: Any | None) -> None:
        with self._lock:
            self._adapter = adapter

    def set_embed_fn(self, embed_fn: Callable[[str], Sequence[float]] | None) -> None:
        with self._lock:
            self._embed_fn = embed_fn

    def _resolve_adapter(self) -> Any | None:
        with self._lock:
            if self._adapter is not None:
                return self._adapter
        try:
            from openprogram.state.backend_adapter import (
                distributed_coordination_enabled,
                get_state_backend_adapter,
            )

            if distributed_coordination_enabled():
                return get_state_backend_adapter()
        except Exception:
            return None
        return None

    def _bump(self, workspace_id: str, field: str, saved_cost_usd: float = 0.0) -> None:
        with self._lock:
            bucket = self._metrics.setdefault(
                workspace_id,
                {"exact_hits": 0, "semantic_hits": 0, "misses": 0, "bypasses": 0, "total_cost_saved_usd": 0.0},
            )
            bucket[field] = int(bucket[field]) + 1
            if saved_cost_usd > 0.0:
                bucket["total_cost_saved_usd"] = round(
                    float(bucket["total_cost_saved_usd"]) + float(saved_cost_usd), 6
                )

    @staticmethod
    def _is_bypass(*, temperature: float | None, cache_control: str | None) -> tuple[bool, dict[str, Any]]:
        cc = parse_cache_control(cache_control)
        if cc["no_cache"] or cc["no_store"]:
            return True, cc
        if isinstance(temperature, bool):
            return True, cc
        if temperature is not None:
            try:
                if not math.isfinite(float(temperature)) or float(temperature) > 0.2:
                    return True, cc
            except (TypeError, ValueError):
                return True, cc
        return False, cc

    def lookup(
        self,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
        endpoint: str,
        model: str,
        prompt_text: str,
        temperature: float | None = None,
        cache_control: str | None = None,
        extra_key: Mapping[str, Any] | None = None,
        principal_scope: str | None = None,
        policy_epoch: str | None = None,
    ) -> CacheLookupResult:
        ws = str(workspace_id or "default").strip() or "default"
        if not self.enabled:
            return CacheLookupResult(hit=False, kind="bypass", payload=None)
        bypass, cc = self._is_bypass(temperature=temperature, cache_control=cache_control)
        if bypass:
            self._bump(ws, "bypasses")
            return CacheLookupResult(hit=False, kind="bypass", payload=None)

        ws_epoch = self._workspace_epoch(ws)
        key = _canonical_cache_key(
            org_id=org_id,
            workspace_id=ws,
            endpoint=endpoint,
            model=model,
            prompt_text=prompt_text,
            extra_key=extra_key,
            principal_scope=principal_scope,
            policy_epoch=policy_epoch,
            cache_epoch=ws_epoch,
        )
        partition = (
            str(org_id or ""),
            ws,
            str(endpoint),
            str(model),
            str(principal_scope or ""),
            str(policy_epoch or ""),
            _extra_digest(extra_key),
            str(ws_epoch),
        )
        now = float(self._clock())
        max_age_limit = cc["max_age"]

        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                age = now - float(entry["created_at"])
                eff_ttl = float(entry["ttl_s"])
                if max_age_limit is not None:
                    eff_ttl = min(eff_ttl, float(max_age_limit))
                if age < eff_ttl:
                    self._entries.move_to_end(key)
                    saved = float(entry.get("unit_cost_usd") or 0.0)
                    self._bump(ws, "exact_hits", saved_cost_usd=saved)
                    return CacheLookupResult(
                        hit=True,
                        kind="exact",
                        payload=copy.deepcopy(entry["payload"]),
                        similarity=1.0,
                        saved_cost_usd=saved,
                        cache_key=key,
                    )
                self._entries.pop(key, None)

        adapter = self._resolve_adapter()
        if adapter is not None:
            raw = None
            try:
                raw = adapter.get(_CACHE_KV_NS, key)
            except Exception:
                _log.debug("gateway response cache KV get failed for %s", key, exc_info=True)
            if raw is not None:
                try:
                    decoded = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
                    remote = json.loads(decoded)
                    if isinstance(remote, dict) and isinstance(remote.get("payload"), dict):
                        age = now - float(remote.get("created_at") or 0.0)
                        eff_ttl = float(remote.get("ttl_s") or self._default_ttl_s)
                        if max_age_limit is not None:
                            eff_ttl = min(eff_ttl, float(max_age_limit))
                        if age < eff_ttl:
                            if isinstance(remote.get("partition"), list):
                                remote["partition"] = tuple(str(p) for p in remote["partition"])
                            else:
                                remote["partition"] = partition
                            saved = float(remote.get("unit_cost_usd") or 0.0)
                            with self._lock:
                                self._entries[key] = remote
                                self._entries.move_to_end(key)
                                while len(self._entries) > self._max_entries:
                                    self._entries.popitem(last=False)
                            self._bump(ws, "exact_hits", saved_cost_usd=saved)
                            return CacheLookupResult(
                                hit=True,
                                kind="exact",
                                payload=copy.deepcopy(remote["payload"]),
                                similarity=1.0,
                                saved_cost_usd=saved,
                                cache_key=key,
                            )
                except (ValueError, UnicodeDecodeError, TypeError):
                    pass

        with self._lock:
            db = self._get_db_locked()
            if db is not None:
                row = db.execute(
                    "SELECT partition_json, payload_json, created_at, ttl_s, unit_cost_usd "
                    "FROM response_cache_entries WHERE cache_key = ?",
                    (key,),
                ).fetchone()
                if row is not None:
                    age = now - float(row["created_at"])
                    eff_ttl = float(row["ttl_s"] or self._default_ttl_s)
                    if max_age_limit is not None:
                        eff_ttl = min(eff_ttl, float(max_age_limit))
                    if age < eff_ttl:
                        try:
                            part_tuple = tuple(str(p) for p in json.loads(str(row["partition_json"])))
                            payload_obj = json.loads(str(row["payload_json"]))
                        except ValueError:
                            part_tuple = partition
                            payload_obj = None
                        if isinstance(payload_obj, dict) and part_tuple == partition:
                            saved = float(row["unit_cost_usd"] or 0.0)
                            self._entries[key] = {
                                "partition": part_tuple,
                                "payload": copy.deepcopy(payload_obj),
                                "created_at": float(row["created_at"]),
                                "ttl_s": float(row["ttl_s"]),
                                "unit_cost_usd": saved,
                                "embedding": None,
                            }
                            self._entries.move_to_end(key)
                            while len(self._entries) > self._max_entries:
                                self._entries.popitem(last=False)
                            self._bump(ws, "exact_hits", saved_cost_usd=saved)
                            return CacheLookupResult(
                                hit=True,
                                kind="exact",
                                payload=copy.deepcopy(payload_obj),
                                similarity=1.0,
                                saved_cost_usd=saved,
                                cache_key=key,
                            )
                    else:
                        db.execute("DELETE FROM response_cache_entries WHERE cache_key = ?", (key,))
                        db.commit()

        embed_fn = self._embed_fn
        if embed_fn is not None and prompt_text.strip():
            query_vec: list[float] | None = None
            try:
                query_vec = [float(x) for x in embed_fn(prompt_text)]
            except Exception:
                _log.debug("gateway response cache embed_fn failed on lookup", exc_info=True)
                query_vec = None
            if query_vec is not None:
                best_sim = 0.0
                best_entry: dict[str, Any] | None = None
                best_key = ""
                p_hash = _partition_digest(partition)
                with self._lock:
                    for ek, ev in list(self._entries.items()):
                        if ev.get("partition") != partition:
                            continue
                        age = now - float(ev["created_at"])
                        eff_ttl = float(ev["ttl_s"])
                        if max_age_limit is not None:
                            eff_ttl = min(eff_ttl, float(max_age_limit))
                        if age >= eff_ttl:
                            continue
                        vec = ev.get("embedding")
                        if not isinstance(vec, list) or not vec:
                            continue
                        sim = _cosine_similarity(query_vec, vec)
                        if sim >= self._semantic_threshold and sim > best_sim:
                            best_sim = sim
                            best_entry = ev
                            best_key = ek
                    db = self._get_db_locked()
                    if db is not None:
                        db_rows = db.execute(
                            "SELECT cache_key, partition_json, payload_json, q_vec, q_scale, created_at, ttl_s, unit_cost_usd "
                            "FROM response_cache_entries "
                            "WHERE partition_hash = ? AND q_vec IS NOT NULL AND (created_at + ttl_s) > ? "
                            "ORDER BY created_at DESC LIMIT 200",
                            (p_hash, now),
                        ).fetchall()
                        for r in db_rows:
                            age = now - float(r["created_at"])
                            eff_ttl = float(r["ttl_s"] or self._default_ttl_s)
                            if max_age_limit is not None:
                                eff_ttl = min(eff_ttl, float(max_age_limit))
                            if age >= eff_ttl:
                                continue
                            try:
                                part_tuple = tuple(str(p) for p in json.loads(str(r["partition_json"])))
                            except ValueError:
                                continue
                            if part_tuple != partition:
                                continue
                            sim = _dequantize_cosine(query_vec, bytes(r["q_vec"] or b""), float(r["q_scale"] or 0.0))
                            if sim >= self._semantic_threshold and sim > best_sim:
                                try:
                                    payload_obj = json.loads(str(r["payload_json"]))
                                except ValueError:
                                    continue
                                if isinstance(payload_obj, dict):
                                    best_sim = sim
                                    best_key = str(r["cache_key"])
                                    best_entry = {
                                        "partition": part_tuple,
                                        "payload": payload_obj,
                                        "created_at": float(r["created_at"]),
                                        "ttl_s": float(r["ttl_s"]),
                                        "unit_cost_usd": float(r["unit_cost_usd"] or 0.0),
                                        "embedding": None,
                                    }
                if best_entry is not None:
                    saved = float(best_entry.get("unit_cost_usd") or 0.0)
                    self._bump(ws, "semantic_hits", saved_cost_usd=saved)
                    return CacheLookupResult(
                        hit=True,
                        kind="semantic",
                        payload=copy.deepcopy(best_entry["payload"]),
                        similarity=round(best_sim, 4),
                        saved_cost_usd=saved,
                        cache_key=best_key,
                    )

        self._bump(ws, "misses")
        return CacheLookupResult(hit=False, kind="miss", payload=None, cache_key=key)

    def put(
        self,
        *,
        workspace_id: str | None = None,
        org_id: str | None = None,
        endpoint: str,
        model: str,
        prompt_text: str,
        payload: Mapping[str, Any],
        temperature: float | None = None,
        cache_control: str | None = None,
        extra_key: Mapping[str, Any] | None = None,
        principal_scope: str | None = None,
        policy_epoch: str | None = None,
        ttl_s: float | None = None,
        unit_cost_usd: float = 0.0,
    ) -> str | None:
        if not self.enabled:
            return None
        bypass, cc = self._is_bypass(temperature=temperature, cache_control=cache_control)
        if bypass or cc["no_store"]:
            return None
        ws = str(workspace_id or "default").strip() or "default"
        eff_ttl = float(ttl_s) if ttl_s is not None else self._default_ttl_s
        if cc["max_age"] is not None:
            eff_ttl = min(eff_ttl, float(cc["max_age"]))
        if eff_ttl <= 0.0:
            return None

        ws_epoch = self._workspace_epoch(ws)
        key = _canonical_cache_key(
            org_id=org_id,
            workspace_id=ws,
            endpoint=endpoint,
            model=model,
            prompt_text=prompt_text,
            extra_key=extra_key,
            principal_scope=principal_scope,
            policy_epoch=policy_epoch,
            cache_epoch=ws_epoch,
        )
        partition = (
            str(org_id or ""),
            ws,
            str(endpoint),
            str(model),
            str(principal_scope or ""),
            str(policy_epoch or ""),
            _extra_digest(extra_key),
            str(ws_epoch),
        )
        emb: list[float] | None = None
        if self._embed_fn is not None and prompt_text.strip():
            try:
                emb = [float(x) for x in self._embed_fn(prompt_text)]
            except Exception:
                _log.debug("gateway response cache embed_fn failed on put", exc_info=True)
                emb = None

        entry: dict[str, Any] = {
            "partition": partition,
            "payload": copy.deepcopy(dict(payload)),
            "created_at": float(self._clock()),
            "ttl_s": eff_ttl,
            "unit_cost_usd": max(0.0, float(unit_cost_usd)),
            "embedding": emb,
        }
        with self._lock:
            self._entries[key] = entry
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_entries:
                self._entries.popitem(last=False)
            db = self._get_db_locked()
            if db is not None:
                q_bytes, q_scale = _quantize_int8(emb) if emb else (None, None)
                p_hash = _partition_digest(partition)
                part_json = json.dumps(list(partition), ensure_ascii=False, separators=(",", ":"))
                pay_json = json.dumps(entry["payload"], ensure_ascii=False, separators=(",", ":"), default=str)
                db.execute(
                    """
                    INSERT INTO response_cache_entries (
                        cache_key, partition_hash, partition_json, workspace_id,
                        payload_json, q_vec, q_scale, created_at, ttl_s, unit_cost_usd
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(cache_key) DO UPDATE SET
                        partition_hash = excluded.partition_hash,
                        partition_json = excluded.partition_json,
                        workspace_id = excluded.workspace_id,
                        payload_json = excluded.payload_json,
                        q_vec = excluded.q_vec,
                        q_scale = excluded.q_scale,
                        created_at = excluded.created_at,
                        ttl_s = excluded.ttl_s,
                        unit_cost_usd = excluded.unit_cost_usd
                    """,
                    (
                        key,
                        p_hash,
                        part_json,
                        ws,
                        pay_json,
                        sqlite3.Binary(q_bytes) if q_bytes is not None else None,
                        q_scale,
                        entry["created_at"],
                        entry["ttl_s"],
                        entry["unit_cost_usd"],
                    ),
                )
                db.execute(
                    "DELETE FROM response_cache_entries WHERE (created_at + ttl_s) <= ?",
                    (entry["created_at"],),
                )
                cnt_row = db.execute("SELECT COUNT(*) FROM response_cache_entries").fetchone()
                total_rows = int(cnt_row[0]) if cnt_row is not None else 0
                if total_rows > self._max_persistent_entries:
                    excess = total_rows - self._max_persistent_entries
                    db.execute(
                        "DELETE FROM response_cache_entries WHERE cache_key IN "
                        "(SELECT cache_key FROM response_cache_entries ORDER BY created_at ASC LIMIT ?)",
                        (excess,),
                    )
                db.commit()

        adapter = self._resolve_adapter()
        if adapter is not None:
            remote_doc = {
                "partition": list(partition),
                "payload": entry["payload"],
                "created_at": entry["created_at"],
                "ttl_s": entry["ttl_s"],
                "unit_cost_usd": entry["unit_cost_usd"],
                "embedding": emb,
            }
            try:
                encoded = json.dumps(remote_doc, ensure_ascii=False, separators=(",", ":"), default=str).encode(
                    "utf-8"
                )
                adapter.set(_CACHE_KV_NS, key, encoded, ttl_s=eff_ttl)
            except Exception:
                _log.debug("gateway response cache KV set failed for %s", key, exc_info=True)
        return key

    def _workspace_epoch(self, ws: str) -> int:
        with self._lock:
            local_epoch = self._epochs.get(ws, 0)
        adapter = self._resolve_adapter()
        if adapter is not None:
            try:
                raw = adapter.get(_CACHE_KV_NS, f"epoch:{ws}")
                if raw is not None:
                    remote_epoch = int(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw))
                    if remote_epoch > local_epoch:
                        with self._lock:
                            self._epochs[ws] = max(self._epochs.get(ws, 0), remote_epoch)
                        return remote_epoch
            except Exception:
                _log.debug("gateway response cache epoch lookup failed for %s", ws, exc_info=True)
        return local_epoch

    def invalidate_workspace(self, workspace_id: str) -> int:
        """Purge cached in-memory, SQLite, and shared KV entries belonging to ``workspace_id``."""
        ws = str(workspace_id or "default").strip() or "default"
        removed = 0
        with self._lock:
            new_epoch = self._epochs.get(ws, 0) + 1
            self._epochs[ws] = new_epoch
            for k in list(self._entries.keys()):
                part = self._entries[k].get("partition")
                if isinstance(part, (tuple, list)) and len(part) >= 2 and part[1] == ws:
                    self._entries.pop(k, None)
                    removed += 1
            db = self._get_db_locked()
            if db is not None:
                cur = db.execute("DELETE FROM response_cache_entries WHERE workspace_id = ?", (ws,))
                db.commit()
                removed = max(removed, int(cur.rowcount or 0))
        adapter = self._resolve_adapter()
        if adapter is not None:
            try:
                adapter.set(_CACHE_KV_NS, f"epoch:{ws}", str(new_epoch).encode("utf-8"), ttl_s=86400.0 * 30.0)
            except Exception:
                _log.debug("gateway response cache KV epoch bump failed for %s", ws, exc_info=True)
        return removed

    def stats(self, *, workspace_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            if workspace_id is not None:
                ws = str(workspace_id or "default").strip() or "default"
                raw = dict(
                    self._metrics.get(
                        ws,
                        {
                            "exact_hits": 0,
                            "semantic_hits": 0,
                            "misses": 0,
                            "bypasses": 0,
                            "total_cost_saved_usd": 0.0,
                        },
                    )
                )
            else:
                raw = {
                    "exact_hits": sum(int(b["exact_hits"]) for b in self._metrics.values()),
                    "semantic_hits": sum(int(b["semantic_hits"]) for b in self._metrics.values()),
                    "misses": sum(int(b["misses"]) for b in self._metrics.values()),
                    "bypasses": sum(int(b["bypasses"]) for b in self._metrics.values()),
                    "total_cost_saved_usd": round(
                        sum(float(b["total_cost_saved_usd"]) for b in self._metrics.values()), 6
                    ),
                }
            hits = int(raw["exact_hits"]) + int(raw["semantic_hits"])
            lookups = hits + int(raw["misses"])
            raw["hit_rate"] = round(hits / lookups, 4) if lookups > 0 else 0.0
            raw["enabled"] = self.enabled
            return raw

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._metrics.clear()
            db = self._get_db_locked()
            if db is not None:
                db.execute("DELETE FROM response_cache_entries")
                db.commit()


_CACHE_LOCK = threading.Lock()
_DEFAULT_CACHE: GatewayResponseCache | None = None


def get_gateway_response_cache() -> GatewayResponseCache:
    global _DEFAULT_CACHE
    with _CACHE_LOCK:
        if _DEFAULT_CACHE is None:
            _DEFAULT_CACHE = GatewayResponseCache()
        return _DEFAULT_CACHE


def reset_gateway_response_cache() -> None:
    global _DEFAULT_CACHE
    with _CACHE_LOCK:
        inst = _DEFAULT_CACHE
        _DEFAULT_CACHE = None
    if inst is not None:
        inst.clear()


__all__ = [
    "CacheLookupResult",
    "GatewayResponseCache",
    "get_gateway_response_cache",
    "parse_cache_control",
    "reset_gateway_response_cache",
    "stream_replay_chunks",
]
