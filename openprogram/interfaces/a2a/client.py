"""Outbound SSRF-safe A2A v0.3/v1.0 agent card discovery & RPC/SSE client."""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from typing import Any, AsyncIterator

import httpcore
import httpx

from openprogram.host.security.safe_http_network import AsyncDecisionNetworkBackend
from openprogram.host.security.url_policy import (
    URLDecision,
    URLPolicyError,
    URLTrustClass,
    evaluate_url,
    normalize_url,
)

_MAX_CARD_BYTES = 524_288
_MAX_RPC_BYTES = 2_097_152
_MAX_SSE_LINE_BYTES = 262_144
_MAX_SSE_EVENTS = 10_000


class A2AClientError(RuntimeError):
    """Raised when an outbound A2A discovery or invocation fails or violates SSRF policy."""

    def __init__(self, message: str, *, is_ssrf_blocked: bool = False) -> None:
        super().__init__(message)
        self.is_ssrf_blocked = is_ssrf_blocked


class PinnedDecisionTransport(httpx.AsyncHTTPTransport):
    """Async httpx transport pinning TCP sockets strictly to ``decision.resolved_ips``."""

    def __init__(self, decision: URLDecision) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=httpx.create_ssl_context(verify=True, trust_env=False),
            network_backend=AsyncDecisionNetworkBackend(decision),
            http1=True,
            max_connections=8,
            max_keepalive_connections=4,
        )


# The managed client that sends what each check here admits.
_MANAGED_CONSUMER = {"a2a_push_webhook": "a2a.push_notification"}


async def evaluate_a2a_url(
    raw_url: str,
    *,
    consumer: str = "a2a_outbound",
    method: str = "POST",
    allow_private: bool = False,
) -> URLDecision:
    url = str(raw_url or "").strip()
    if not url:
        raise A2AClientError("target URL must not be empty")
    try:
        norm = normalize_url(url)
        if allow_private:
            return await asyncio.to_thread(
                evaluate_url,
                consumer,
                method,
                url,
                trust_class=URLTrustClass.LOOPBACK_CALLBACK,
                allowed_methods=frozenset({method}),
                allowed_ports=None,
                callback_origin=norm.origin,
            )
        from openprogram.host.security.safe_http import proxy_resolves

        # The request goes through a managed client: decide as it will.
        managed = _MANAGED_CONSUMER.get(consumer, "a2a.remote_agent")
        return await asyncio.to_thread(
            lambda: evaluate_url(
                consumer,
                method,
                url,
                trust_class=URLTrustClass.UNTRUSTED_PUBLIC,
                allowed_methods=frozenset({method}),
                proxy_resolves=proxy_resolves(managed, url),
            )
        )
    except URLPolicyError as exc:
        raise A2AClientError(f"SSRF policy rejected {url!r}: {exc}", is_ssrf_blocked=True) from exc


# Refusals of what a remote agent sent back, as opposed to where we connect.
_RESPONSE_POLICY_REASONS = frozenset({
    "BODY_TOO_LARGE",
    "CONTENT_ENCODING_FORBIDDEN",
    "CONTENT_LENGTH_INVALID",
    "HEADERS_TOO_LARGE",
    "MIME_TYPE_FORBIDDEN",
    "OVERALL_TIMEOUT",
    "REDIRECT_FORBIDDEN",
    "TOO_MANY_HEADERS",
})


def _managed_refusal(decision: URLDecision, exc: URLPolicyError) -> A2AClientError:
    if exc.reason in _RESPONSE_POLICY_REASONS:
        return A2AClientError(f"remote A2A agent {decision.origin} reply refused: {exc.reason}")
    return A2AClientError(f"SSRF policy rejected {decision.origin}: {exc.reason}", is_ssrf_blocked=True)


def _coerce_message(
    text_or_message: str | dict[str, Any],
    *,
    context_id: str | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    if isinstance(text_or_message, dict):
        msg = dict(text_or_message)
        msg.setdefault("kind", "message")
        msg.setdefault("role", "user")
        msg.setdefault("messageId", f"msg_{secrets.token_urlsafe(8)}")
    else:
        msg = {
            "kind": "message",
            "messageId": f"msg_{secrets.token_urlsafe(8)}",
            "role": "user",
            "parts": [{"kind": "text", "text": str(text_or_message)}],
        }
    if context_id:
        msg["contextId"] = context_id
    if task_id:
        msg["taskId"] = task_id
    return msg


async def _read_bounded_json_response(resp: httpx.Response, *, max_bytes: int, label: str) -> Any:
    raw_len = resp.headers.get("content-length")
    if raw_len is not None:
        try:
            if int(raw_len) > max_bytes:
                raise A2AClientError(f"{label} exceeded {max_bytes} byte limit")
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in resp.aiter_bytes():
        total += len(chunk)
        if total > max_bytes:
            raise A2AClientError(f"{label} exceeded {max_bytes} byte limit")
        chunks.append(chunk)
    try:
        return json.loads(b"".join(chunks))
    except ValueError as exc:
        raise A2AClientError(f"invalid {label} JSON: {exc}") from exc


class A2AClient:
    """Async client for discovering and calling external A2A agents."""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self._transport = transport
        self._timeout_s = max(1.0, float(timeout_s))

    def _client(
        self,
        *,
        decision: URLDecision,
        headers: dict[str, str] | None = None,
    ) -> httpx.AsyncClient:
        from openprogram.state.trace_context import current_traceparent

        hdrs = dict(headers or {})
        if not any(k.lower() == "traceparent" for k in hdrs):
            if tp := current_traceparent():
                hdrs["traceparent"] = tp
        if self._transport is None and decision.trust_class == URLTrustClass.UNTRUSTED_PUBLIC:
            # A remote agent's URL is the caller's choice: the managed client
            # re-checks every request against public-only, no-redirect policy.
            from openprogram.host.security.safe_http import safe_async_client

            client = safe_async_client("a2a.remote_agent", timeout=self._timeout_s)
            client.headers.update(hdrs)
            return client
        # A transport the caller supplied (tests), or allow_private: the one
        # numeric loopback address evaluate_a2a_url accepted, dialled pinned.
        transport = self._transport if self._transport is not None else PinnedDecisionTransport(decision)
        return httpx.AsyncClient(
            transport=transport,
            timeout=self._timeout_s,
            follow_redirects=False,
            headers=hdrs,
        )

    async def discover_agent_card(
        self,
        base_url: str,
        *,
        allow_private: bool = False,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        decision = await evaluate_a2a_url(base_url, method="GET", allow_private=allow_private)
        safe_base = decision.normalized_url.rstrip("/")
        async with self._client(decision=decision, headers=headers) as client:
            last_err: str | None = None
            for suffix in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
                target = safe_base if safe_base.endswith(suffix) else f"{safe_base}{suffix}"
                try:
                    async with client.stream("GET", target) as resp:
                        if resp.status_code == 200:
                            card = await _read_bounded_json_response(
                                resp, max_bytes=_MAX_CARD_BYTES, label="AgentCard"
                            )
                            if not isinstance(card, dict) or not card.get("name") or not card.get("url"):
                                raise A2AClientError("remote AgentCard missing required name or url")
                            return card
                        last_err = f"HTTP {resp.status_code}"
                except (httpx.HTTPError, URLPolicyError) as exc:
                    last_err = str(exc)
                    continue
        raise A2AClientError(f"failed to discover A2A AgentCard from {safe_base}: {last_err}")

    async def _post_rpc(
        self,
        agent_url: str,
        req: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> Any:
        decision = await evaluate_a2a_url(agent_url, method="POST", allow_private=allow_private)
        try:
            async with self._client(decision=decision, headers=headers) as client:
                async with client.stream("POST", decision.normalized_url, json=req) as resp:
                    resp.raise_for_status()
                    body = await _read_bounded_json_response(
                        resp, max_bytes=_MAX_RPC_BYTES, label="A2A RPC response"
                    )
        except URLPolicyError as exc:
            raise _managed_refusal(decision, exc) from exc
        if isinstance(body, dict) and body.get("error"):
            raise A2AClientError(f"A2A RPC error: {body['error']}")
        return body.get("result") if isinstance(body, dict) else {}

    async def send_message(
        self,
        agent_url: str,
        text_or_message: str | dict[str, Any],
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> dict[str, Any]:
        req = {
            "jsonrpc": "2.0",
            "id": secrets.token_hex(6),
            "method": "message/send",
            "params": {"message": _coerce_message(text_or_message, context_id=context_id, task_id=task_id)},
        }
        return await self._post_rpc(agent_url, req, headers=headers, allow_private=allow_private)

    async def _stream_rpc(
        self,
        agent_url: str,
        req: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        decision = await evaluate_a2a_url(agent_url, method="POST", allow_private=allow_private)
        deadline = time.monotonic() + max(5.0, self._timeout_s * 4.0)
        events_seen = 0
        try:
            async with self._client(
                decision=decision,
                headers={**dict(headers or {}), "Accept": "text/event-stream"},
            ) as client:
                async with client.stream("POST", decision.normalized_url, json=req) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if time.monotonic() > deadline:
                            raise A2AClientError("A2A stream exceeded overall timeout")
                        if len(line.encode("utf-8")) > _MAX_SSE_LINE_BYTES:
                            raise A2AClientError("A2A SSE line exceeded maximum size limit")
                        clean = line.strip()
                        if not clean.startswith("data:"):
                            continue
                        data_str = clean[5:].strip()
                        if not data_str:
                            continue
                        events_seen += 1
                        if events_seen > _MAX_SSE_EVENTS:
                            raise A2AClientError("A2A stream exceeded maximum event limit")
                        try:
                            parsed = json.loads(data_str)
                        except ValueError as exc:
                            raise A2AClientError(f"invalid A2A SSE JSON frame: {exc}") from exc
                        if isinstance(parsed, dict):
                            if parsed.get("error") is not None:
                                err = parsed["error"]
                                msg = err.get("message") if isinstance(err, dict) else str(err)
                                raise A2AClientError(f"A2A SSE JSON-RPC error: {msg}")
                            if "result" in parsed:
                                yield parsed["result"]
        except URLPolicyError as exc:
            raise _managed_refusal(decision, exc) from exc

    async def stream_message(
        self,
        agent_url: str,
        text_or_message: str | dict[str, Any],
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        req = {
            "jsonrpc": "2.0",
            "id": secrets.token_hex(6),
            "method": "message/stream",
            "params": {"message": _coerce_message(text_or_message, context_id=context_id, task_id=task_id)},
        }
        async for ev in self._stream_rpc(agent_url, req, headers=headers, allow_private=allow_private):
            yield ev

    async def resubscribe_task(
        self,
        agent_url: str,
        task_id: str,
        *,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        req = {
            "jsonrpc": "2.0",
            "id": secrets.token_hex(6),
            "method": "tasks/resubscribe",
            "params": {"id": task_id},
        }
        async for ev in self._stream_rpc(agent_url, req, headers=headers, allow_private=allow_private):
            yield ev

    async def list_tasks(
        self,
        agent_url: str,
        *,
        context_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": int(limit)}
        if context_id is not None:
            params["contextId"] = context_id
        if status is not None:
            params["status"] = status
        req = {"jsonrpc": "2.0", "id": secrets.token_hex(6), "method": "tasks/list", "params": params}
        return await self._post_rpc(agent_url, req, headers=headers, allow_private=allow_private)

    async def set_push_notification_config(
        self,
        agent_url: str,
        task_id: str,
        push_notification_config: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> dict[str, Any]:
        req = {
            "jsonrpc": "2.0",
            "id": secrets.token_hex(6),
            "method": "tasks/pushNotificationConfig/set",
            "params": {"id": task_id, "pushNotificationConfig": dict(push_notification_config)},
        }
        return await self._post_rpc(agent_url, req, headers=headers, allow_private=allow_private)

    async def get_push_notification_config(
        self,
        agent_url: str,
        task_id: str,
        *,
        config_id: str | None = None,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"id": task_id}
        if config_id is not None:
            params["pushNotificationConfigId"] = config_id
        req = {
            "jsonrpc": "2.0",
            "id": secrets.token_hex(6),
            "method": "tasks/pushNotificationConfig/get",
            "params": params,
        }
        return await self._post_rpc(agent_url, req, headers=headers, allow_private=allow_private)

    async def list_push_notification_configs(
        self,
        agent_url: str,
        task_id: str,
        *,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> list[dict[str, Any]]:
        req = {
            "jsonrpc": "2.0",
            "id": secrets.token_hex(6),
            "method": "tasks/pushNotificationConfig/list",
            "params": {"id": task_id},
        }
        res = await self._post_rpc(agent_url, req, headers=headers, allow_private=allow_private)
        if isinstance(res, list):
            return list(res)
        if isinstance(res, dict) and isinstance(res.get("configs"), list):
            return list(res["configs"])
        return []

    async def delete_push_notification_config(
        self,
        agent_url: str,
        task_id: str,
        config_id: str,
        *,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> dict[str, Any]:
        req = {
            "jsonrpc": "2.0",
            "id": secrets.token_hex(6),
            "method": "tasks/pushNotificationConfig/delete",
            "params": {"id": task_id, "pushNotificationConfigId": config_id},
        }
        return await self._post_rpc(agent_url, req, headers=headers, allow_private=allow_private)

    async def get_authenticated_extended_card(
        self,
        agent_url: str,
        *,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> dict[str, Any]:
        req = {
            "jsonrpc": "2.0",
            "id": secrets.token_hex(6),
            "method": "agent/getAuthenticatedExtendedCard",
            "params": {},
        }
        return await self._post_rpc(agent_url, req, headers=headers, allow_private=allow_private)

    async def get_task(
        self,
        agent_url: str,
        task_id: str,
        *,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> dict[str, Any]:
        req = {"jsonrpc": "2.0", "id": secrets.token_hex(6), "method": "tasks/get", "params": {"id": task_id}}
        return await self._post_rpc(agent_url, req, headers=headers, allow_private=allow_private)

    async def cancel_task(
        self,
        agent_url: str,
        task_id: str,
        *,
        headers: dict[str, str] | None = None,
        allow_private: bool = False,
    ) -> dict[str, Any]:
        req = {"jsonrpc": "2.0", "id": secrets.token_hex(6), "method": "tasks/cancel", "params": {"id": task_id}}
        return await self._post_rpc(agent_url, req, headers=headers, allow_private=allow_private)


__all__ = ["A2AClient", "A2AClientError", "PinnedDecisionTransport", "evaluate_a2a_url"]
