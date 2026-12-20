"""First-party OpenAI Responses API WebSocket streaming and ``/responses/compact`` client."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
import hashlib
import json
import logging
import math
import os
import time
from typing import Any
from urllib.parse import urlsplit
import weakref

_log = logging.getLogger(__name__)


class _ResponsesWSTurnError(RuntimeError):
    """Non-transport API error frame returned over Responses WebSocket."""


def _is_stale_prev_response_error(err_text: str) -> bool:
    low = str(err_text or "").lower()
    return (
        "previous_response_id" in low
        or "previous_response_not_found" in low
        or ("404" in low and "response" in low)
        or ("expired" in low and "response" in low)
    )

RESPONSES_WS_BETA = "responses_websockets=2026-02-06"
_KEEP_IDLE_S = 10 * 60.0
_KEEP_AGE_S = 55 * 60.0
_KEEP_MAX = 16
_SHUN_S = 10 * 60.0

_HTTP_ONLY_HEADERS = frozenset({
    "connection",
    "content-length",
    "content-type",
    "host",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
})


def responses_ws_enabled(model_provider: str | None, base_url: str | None) -> bool:
    """Return True when OpenAI Responses requests should attempt persistent WebSocket transport."""
    mode = os.environ.get("OPENPROGRAM_OPENAI_RESPONSES_WS", "auto").strip().lower()
    if mode in {"0", "false", "no", "off"}:
        return False
    prov = str(model_provider or "").strip().lower()
    if prov in {"xai-subscription", "xai", "github-copilot"}:
        return False
    url = str(base_url or "").strip().lower()
    if "copilot" in url:
        return False
    if mode in {"1", "true", "yes", "on"}:
        return True
    host = ""
    if url:
        try:
            host = (urlsplit(url).hostname or "").lower()
        except ValueError:
            host = ""
    return (not host or host == "api.openai.com") and prov in {"", "openai", "openai-responses"}


def responses_ws_url(base_url: str | None) -> str:
    """Resolve the WebSocket URL for the OpenAI Responses endpoint."""
    raw = str(base_url or "").strip().rstrip("/") or "https://api.openai.com/v1"
    if not raw.endswith("/responses"):
        raw = f"{raw}/responses"
    if raw.startswith("https://"):
        return "wss://" + raw[len("https://"):]
    if raw.startswith("http://"):
        return "ws://" + raw[len("http://"):]
    return raw


_shunned_hosts: dict[str, float] = {}


def _is_shunned(host: str) -> bool:
    until = _shunned_hosts.get(host)
    if until is None:
        return False
    if time.monotonic() >= until:
        _shunned_hosts.pop(host, None)
        return False
    return True


def _shun(host: str) -> None:
    if host:
        _shunned_hosts[host] = time.monotonic() + _SHUN_S


def _item_digest(item: Any) -> str | None:
    try:
        raw = json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except TypeError:
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


@dataclass
class _TurnShape:
    fields: dict[str, str]
    input_items: list[Any]
    digests: list[str]

    @classmethod
    def of(cls, body: dict[str, Any]) -> "_TurnShape | None":
        if "previous_response_id" in body or not isinstance(body.get("input"), list):
            return None
        digests = [_item_digest(item) for item in body["input"]]
        if any(d is None for d in digests):
            return None
        fields = {
            k: json.dumps(v, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            for k, v in body.items()
            if k not in {"input", "stream", "client_metadata", "stream_options"}
        }
        return cls(fields=fields, input_items=list(body["input"]), digests=digests)  # type: ignore[arg-type]


@dataclass
class _KeptSocket:
    connection: Any
    key: str
    host: str
    opened: float
    used: float = 0.0
    fields: dict[str, str] | None = None
    input_digests: list[str] = field(default_factory=list)
    output_digests: list[str] = field(default_factory=list)
    reply_id: str = ""

    def delta_body(self, body: dict[str, Any], shape: _TurnShape) -> dict[str, Any] | None:
        if not self.reply_id or self.fields is None or shape.fields != self.fields:
            return None
        carried = self.input_digests + self.output_digests
        if len(shape.digests) <= len(carried) or shape.digests[: len(carried)] != carried:
            return None
        return {
            "previous_response_id": self.reply_id,
            **{k: v for k, v in body.items() if k not in {"input", "stream"}},
            "input": shape.input_items[len(carried):],
        }

    async def close(self) -> None:
        try:
            await self.connection.close()
        except Exception:
            _log.debug("closing OpenAI Responses WebSocket failed", exc_info=True)


_POOLS: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, _KeptSocket]]" = (
    weakref.WeakKeyDictionary()
)
_CLOSER_REGISTERED = False


async def drain_responses_ws_pool() -> None:
    """Close all kept OpenAI Responses WebSockets on the running event loop."""
    loop = asyncio.get_running_loop()
    pool = _POOLS.pop(loop, None)
    if not pool:
        return
    await asyncio.gather(*(k.close() for k in pool.values()), return_exceptions=True)


def _loop_pool() -> dict[str, _KeptSocket]:
    global _CLOSER_REGISTERED
    if not _CLOSER_REGISTERED:
        from openprogram.models.providers.http_transport.http_client import register_loop_closer

        register_loop_closer(drain_responses_ws_pool)
        _CLOSER_REGISTERED = True
    loop = asyncio.get_running_loop()
    pool = _POOLS.get(loop)
    if pool is None:
        pool = _POOLS[loop] = {}
    return pool


def _keep_key(ws_url: str, headers: dict[str, str], body: dict[str, Any]) -> str:
    meta = body.get("prompt_cache_key")
    if not isinstance(meta, str) or not meta:
        return ""
    auth_sig = hashlib.sha256((headers.get("Authorization") or "").encode("utf-8")).hexdigest()[:16]
    return f"{ws_url}|{auth_sig}|{meta}"


def _close_in_background(kept: _KeptSocket, *, what: str) -> None:
    from openprogram.host._platform.asyncio import run_in_background

    run_in_background(kept.close(), what=what)


def _take_kept(key: str) -> _KeptSocket | None:
    if not key:
        return None
    kept = _loop_pool().pop(key, None)
    if kept is None:
        return None
    now = time.monotonic()
    already_closed = getattr(kept.connection, "close_code", None) is not None
    if already_closed or (now - kept.used) > _KEEP_IDLE_S or (now - kept.opened) > _KEEP_AGE_S:
        _close_in_background(kept, what="closing stale OpenAI Responses WebSocket")
        return None
    return kept


def _park_kept(kept: _KeptSocket) -> None:
    if not kept.key:
        _close_in_background(kept, what="closing unkeyed OpenAI Responses WebSocket")
        return
    pool = _loop_pool()
    old = pool.pop(kept.key, None)
    if old is not None and old is not kept:
        _close_in_background(old, what="closing replaced OpenAI Responses WebSocket")
    while len(pool) >= _KEEP_MAX:
        evict_key = min(pool, key=lambda k: pool[k].used)
        evicted = pool.pop(evict_key)
        _close_in_background(evicted, what="closing evicted OpenAI Responses WebSocket")
    kept.used = time.monotonic()
    pool[kept.key] = kept


def _parse_ws_frame(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


async def try_open_responses_ws_turn(
    *,
    base_url: str | None,
    api_key: str,
    headers: dict[str, str] | None,
    body: dict[str, Any],
    signal: Any = None,
    idle_timeout_s: float = 120.0,
    on_headers: Callable[[Any], None] | None = None,
) -> AsyncIterator[dict[str, Any]] | None:
    """Attempt a Responses turn over persistent WebSocket; return ``None`` to fall back to HTTP SSE."""
    if body.get("stream") is False or body.get("background"):
        return None
    try:
        from websockets.asyncio.client import connect
        from websockets.exceptions import InvalidStatus
    except ImportError:
        return None

    eff_idle_s: float | None = (
        float(idle_timeout_s)
        if idle_timeout_s is not None and math.isfinite(idle_timeout_s) and idle_timeout_s > 0
        else None
    )

    ws_url = responses_ws_url(base_url)
    host = urlsplit(ws_url).netloc

    from openprogram.host.security.http_proxy import proxy_for_url
    from openprogram.host.security.url_policy import (
        OwnerURLException,
        URLTrustClass,
        evaluate_url,
        normalize_origin,
    )

    ws_parts = urlsplit(ws_url)
    http_scheme = "http" if ws_parts.scheme.lower() == "ws" else "https"
    http_equiv = f"{http_scheme}://{ws_parts.netloc}{ws_parts.path or '/v1/responses'}"
    # Enforce both SSRF policy and Wave 38C tenant egress_allowed_domains off
    # the event loop so synchronous DNS resolution never stalls async turns;
    # let URLPolicyError propagate!
    origin = normalize_origin(http_equiv)

    def _evaluate_ws_target() -> str | None:
        resolved_proxy = proxy_for_url(http_equiv)
        evaluate_url(
            "provider.openai.sdk",
            "GET",
            http_equiv,
            trust_class=URLTrustClass.CONFIGURED_SERVICE,
            allowed_schemes=frozenset({"http", "https"}),
            allowed_methods=frozenset({"GET"}),
            allowed_ports=None,
            configured_origin=origin,
            exceptions=(OwnerURLException(consumer="provider.openai.sdk", origin=origin),),
            proxy_resolves=bool(resolved_proxy),
            enforce_egress_policy=True,
        )
        return resolved_proxy

    proxy_url = await asyncio.to_thread(_evaluate_ws_target)

    if _is_shunned(host):
        return None

    req_headers: dict[str, str] = {
        k: v
        for k, v in (headers or {}).items()
        if str(k).lower() not in _HTTP_ONLY_HEADERS
    }
    if api_key and not any(k.lower() == "authorization" for k in req_headers):
        req_headers["Authorization"] = f"Bearer {api_key}"
    req_headers["OpenAI-Beta"] = RESPONSES_WS_BETA

    key = _keep_key(ws_url, req_headers, body)
    shape = _TurnShape.of(body) if key else None
    if shape is None:
        key = ""
    full_payload = {k: v for k, v in body.items() if k != "stream"}

    async def _send_and_peek(kept: _KeptSocket, payload: dict[str, Any], *, reused: bool) -> list[dict[str, Any]] | None:
        wire_msg = json.dumps({"type": "response.create", **payload}, ensure_ascii=False)
        await kept.connection.send(wire_msg)
        prelude: list[dict[str, Any]] = []
        for _ in range(8):
            if signal is not None and callable(getattr(signal, "is_set", None)) and signal.is_set():
                raise asyncio.CancelledError()
            raw = await asyncio.wait_for(kept.connection.recv(), timeout=eff_idle_s)
            frame = _parse_ws_frame(raw)
            if frame is None:
                continue
            ftype = frame.get("type")
            if ftype == "error":
                err = frame.get("error") if isinstance(frame.get("error"), dict) else {}
                await kept.close()
                if reused:
                    return None
                code = str(err.get("code") or "")
                if code in {"websocket_connection_limit_reached", "unsupported_websocket_protocol"}:
                    _shun(host)
                    return None
                raise _ResponsesWSTurnError(json.dumps(err or frame, ensure_ascii=False))
            prelude.append(frame)
            return prelude
        return prelude

    kept = _take_kept(key)
    prelude: list[dict[str, Any]] | None = None
    if kept is not None and shape is not None:
        delta = kept.delta_body(body, shape)
        try:
            prelude = await _send_and_peek(kept, delta if delta is not None else full_payload, reused=True)
        except asyncio.CancelledError:
            await kept.close()
            raise
        except Exception:
            await kept.close()
            kept = None
            prelude = None
        if prelude is None:
            kept = None

    async def _connect_ws() -> Any:
        conn = await connect(
            ws_url,
            additional_headers=req_headers,
            proxy=proxy_url,
            open_timeout=30.0,
            max_size=None,
            ping_interval=None,
        )
        if callable(on_headers):
            resp_hdrs = getattr(getattr(conn, "response", None), "headers", None)
            if resp_hdrs is not None:
                on_headers(resp_hdrs)
        return conn

    if kept is None:
        try:
            conn = await _connect_ws()
        except InvalidStatus as exc:
            status = getattr(getattr(exc, "response", None), "status_code", 0)
            if status not in (401, 403, 429) and status < 500:
                _shun(host)
            _log.debug("OpenAI Responses WS handshake rejected (%s); falling back to HTTP", status)
            return None
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            _shun(host)
            _log.debug("OpenAI Responses WS dial failed (%s); falling back to HTTP", exc)
            return None

        now = time.monotonic()
        kept = _KeptSocket(connection=conn, key=key, host=host, opened=now, used=now)
        try:
            prelude = await _send_and_peek(kept, full_payload, reused=False)
        except asyncio.CancelledError:
            await kept.close()
            raise
        except _ResponsesWSTurnError as turn_exc:
            await kept.close()
            if "previous_response_id" not in full_payload or not _is_stale_prev_response_error(str(turn_exc)):
                raise
            _log.debug("OpenAI Responses WS stale previous_response_id; retrying full context")
            full_payload = {k: v for k, v in full_payload.items() if k != "previous_response_id"}
            try:
                conn = await _connect_ws()
            except asyncio.CancelledError:
                raise
            except Exception:
                return None
            retry_now = time.monotonic()
            kept = _KeptSocket(connection=conn, key="", host=host, opened=retry_now, used=retry_now)
            try:
                prelude = await _send_and_peek(kept, full_payload, reused=False)
            except (asyncio.CancelledError, _ResponsesWSTurnError):
                await kept.close()
                raise
            except Exception:
                await kept.close()
                return None
        except Exception:
            await kept.close()
            return None
        if prelude is None:
            await kept.close()
            return None

    async def _iter_frames() -> AsyncIterator[dict[str, Any]]:
        completed = False
        reply_id = ""
        output_digests: list[str] = []
        try:
            for frame in prelude or ():
                if frame.get("type") in {"response.completed", "response.done", "response.failed", "response.incomplete"}:
                    completed = frame.get("type") in {"response.completed", "response.done"}
                    resp = frame.get("response") if isinstance(frame.get("response"), dict) else {}
                    reply_id = str(resp.get("id") or "")
                elif frame.get("type") == "response.output_item.done":
                    item = frame.get("item")
                    dig = _item_digest(item) if item is not None else None
                    if dig:
                        output_digests.append(dig)
                yield frame
                if frame.get("type") in {"response.completed", "response.done", "response.failed", "response.incomplete"}:
                    return

            while True:
                if signal is not None and callable(getattr(signal, "is_set", None)) and signal.is_set():
                    break
                raw = await asyncio.wait_for(kept.connection.recv(), timeout=eff_idle_s)
                frame = _parse_ws_frame(raw)
                if frame is None:
                    continue
                ftype = frame.get("type")
                if ftype == "error":
                    err = frame.get("error") if isinstance(frame.get("error"), dict) else {}
                    raise RuntimeError(json.dumps(err or frame, ensure_ascii=False))
                if ftype == "response.output_item.done":
                    item = frame.get("item")
                    dig = _item_digest(item) if item is not None else None
                    if dig:
                        output_digests.append(dig)
                yield frame
                if ftype in {"response.completed", "response.done", "response.failed", "response.incomplete"}:
                    completed = ftype in {"response.completed", "response.done"}
                    resp = frame.get("response") if isinstance(frame.get("response"), dict) else {}
                    reply_id = str(resp.get("id") or "")
                    break
        finally:
            if completed and kept.key and shape is not None and reply_id and len(output_digests) > 0:
                kept.fields = shape.fields
                kept.input_digests = list(shape.digests)
                kept.output_digests = output_digests
                kept.reply_id = reply_id
                _park_kept(kept)
            else:
                await kept.close()

    return _iter_frames()


def _responses_http_client(
    base_url: str | None,
    api_key: str,
    headers: dict[str, str] | None,
    *,
    default_content_type: str | None = None,
) -> tuple[str, Any, dict[str, str]]:
    from openprogram.host.security.url_policy import OwnerURLException, normalize_origin
    from openprogram.models.providers.http_transport.http_client import get_shared_async_client

    eff_base = str(base_url or "").strip().rstrip("/") or "https://api.openai.com/v1"
    origin = normalize_origin(eff_base)
    client = get_shared_async_client(
        "openai-sdk",
        consumer="provider.openai.sdk",
        configured_origin=origin,
        owner_exception=OwnerURLException(consumer="provider.openai.sdk", origin=origin),
    )
    req_headers: dict[str, str] = {}
    if default_content_type:
        req_headers["Content-Type"] = default_content_type
    if headers:
        req_headers.update(headers)
    if api_key and not any(k.lower() == "authorization" for k in req_headers):
        req_headers["Authorization"] = f"Bearer {api_key}"
    return eff_base, client, req_headers


async def compact_responses(
    *,
    base_url: str | None,
    api_key: str,
    model_id: str,
    input_items: list[dict[str, Any]],
    instructions: str | None = None,
    headers: dict[str, str] | None = None,
    timeout_s: float = 45.0,
) -> dict[str, Any]:
    """Call OpenAI ``POST /responses/compact`` for stateful encrypted server compaction."""
    eff_base, client, req_headers = _responses_http_client(
        base_url, api_key, headers, default_content_type="application/json"
    )
    payload: dict[str, Any] = {"model": model_id, "input": input_items}
    if instructions:
        payload["instructions"] = instructions
    resp = await client.post(
        f"{eff_base}/responses/compact",
        headers=req_headers,
        json=payload,
        timeout=timeout_s,
    )
    if resp.status_code < 200 or resp.status_code >= 300:
        raise RuntimeError(f"POST /responses/compact failed ({resp.status_code}): {resp.text[:300]}")
    parsed = resp.json()
    if not isinstance(parsed, dict):
        raise RuntimeError("POST /responses/compact returned non-object JSON")
    return parsed


async def poll_background_response(
    *,
    base_url: str | None,
    api_key: str,
    response_id: str,
    headers: dict[str, str] | None = None,
    timeout_s: float = 30.0,
    poll_interval_s: float = 1.0,
    signal: Any = None,
) -> dict[str, Any]:
    """Poll OpenAI ``GET /responses/{response_id}`` until terminal status or timeout."""
    import re
    from urllib.parse import quote

    rid = str(response_id or "").strip()
    if not rid or not re.fullmatch(r"[A-Za-z0-9._-]+", rid):
        raise ValueError("response_id must be a safe alphanumeric/._- identifier")
    encoded_rid = quote(rid, safe="")
    eff_base, client, req_headers = _responses_http_client(base_url, api_key, headers)

    deadline = time.monotonic() + max(0.5, float(timeout_s))
    step_s = max(0.05, float(poll_interval_s))
    while True:
        if signal is not None and callable(getattr(signal, "is_set", None)) and signal.is_set():
            raise asyncio.CancelledError("background response poll cancelled")
        resp = await client.get(
            f"{eff_base}/responses/{encoded_rid}",
            headers=req_headers,
            timeout=min(15.0, max(1.0, deadline - time.monotonic())),
        )
        if resp.status_code < 200 or resp.status_code >= 300:
            raise RuntimeError(f"GET /responses/{rid} failed ({resp.status_code}): {resp.text[:300]}")
        parsed = resp.json()
        if not isinstance(parsed, dict):
            raise RuntimeError(f"GET /responses/{rid} returned non-object JSON")
        status = str(parsed.get("status") or "").strip().lower()
        if status in {"completed", "failed", "cancelled", "incomplete"}:
            return parsed
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"background response {rid} did not finish within {timeout_s}s")
        await asyncio.sleep(min(step_s, remaining))


__all__ = [
    "RESPONSES_WS_BETA",
    "compact_responses",
    "poll_background_response",
    "responses_ws_enabled",
    "responses_ws_url",
    "try_open_responses_ws_turn",
]
