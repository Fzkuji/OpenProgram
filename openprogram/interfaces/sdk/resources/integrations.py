"""Integrations: webhooks, triggers, A2A, MCP and code forges."""
from __future__ import annotations

import uuid
from typing import Any, AsyncIterator

from openprogram.interfaces.sdk.errors import RequestError
from openprogram.interfaces.sdk.resources._base import Resource, _quote


class AsyncWebhookDeadLetters(Resource):
    """Webhook deliveries that failed for good, kept for replay."""

    async def list(self, *, limit: int = 100) -> list[dict[str, Any]]:
        """List dead-lettered webhook deliveries."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/webhooks/dlq?limit={max(1, int(limit))}")
        return list(res.get("dlq") or ()) if isinstance(res, dict) else []

    async def replay(self, delivery_id: str) -> dict[str, Any]:
        """Replay a dead-lettered webhook delivery."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(delivery_id, safe="")
        res = await connection.http("POST", f"/api/webhooks/dlq/{encoded}/replay", body={})
        return res if isinstance(res, dict) else {}


class AsyncTriggerDeadLetters(Resource):
    """Trigger firings that failed for good, kept for replay."""

    async def list(self, *, workspace_id: str | None = None, status: str | None = None) -> dict[str, Any]:
        """Trigger firings that failed for good."""
        params: list[str] = []
        if workspace_id is not None:
            params.append(f"workspace_id={_quote(workspace_id)}")
        if status is not None:
            params.append(f"status={_quote(status)}")
        suffix = f"?{'&'.join(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/triggers/dlq{suffix}")
        return res if isinstance(res, dict) else {}

    async def replay(self, dlq_id: str) -> dict[str, Any]:
        """Fire dead-lettered trigger ``dlq_id`` again."""
        connection = await self._connected()
        res = await connection.http("POST", f"/api/triggers/dlq/{_quote(dlq_id)}/replay", body={})
        return res if isinstance(res, dict) else {}


class AsyncMCPPins(Resource):
    """Pinned MCP tool definitions and their drift."""

    async def list(
        self,
        *,
        server_name: str | None = None,
        status: str | None = None,
        workspace_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List pinned, pending, or quarantined MCP tool manifests."""
        import urllib.parse

        params: dict[str, str] = {}
        if server_name:
            params["server_name"] = server_name
        if status:
            params["status"] = status
        if workspace_id:
            params["workspace_id"] = workspace_id
        suffix = f"?{urllib.parse.urlencode(params)}" if params else ""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mcp/pins{suffix}")
        return list(res["pins"]) if isinstance(res, dict) and isinstance(res.get("pins"), list) else []

    async def list_drifts(
        self,
        *,
        server_name: str | None = None,
        event_kind: str | None = None,
        workspace_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """List MCP supply-chain drift, rug-pull, and tool-poisoning audit events."""
        import urllib.parse

        params: dict[str, str] = {"limit": str(int(limit))}
        if server_name:
            params["server_name"] = server_name
        if event_kind:
            params["event_kind"] = event_kind
        if workspace_id:
            params["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("GET", f"/api/mcp/pins/drifts?{urllib.parse.urlencode(params)}")
        return list(res["drifts"]) if isinstance(res, dict) and isinstance(res.get("drifts"), list) else []

    async def set_policy(
        self,
        *,
        mode: str = "tofu",
        block_poisoned_descriptions: bool = True,
        quarantine_on_drift: bool = True,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Configure MCP supply-chain pinning mode (tofu | strict_lock | audit_only)."""
        connection = await self._connected()
        res = await connection.http(
            "PUT",
            "/api/mcp/pins/policy",
            body={
                "mode": mode,
                "block_poisoned_descriptions": bool(block_poisoned_descriptions),
                "quarantine_on_drift": bool(quarantine_on_drift),
                "workspace_id": workspace_id,
            },
        )
        return res if isinstance(res, dict) else {}

    async def approve(
        self,
        server_name: str,
        tool_name: str,
        *,
        expected_sha256: str | None = None,
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Approve a pending or quarantined MCP tool pin and resync live server tools."""
        body: dict[str, Any] = {"workspace_id": workspace_id}
        if expected_sha256:
            body["expected_sha256"] = expected_sha256
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mcp/pins/{_quote(server_name)}/{_quote(tool_name)}/approve",
            body=body,
        )
        return res if isinstance(res, dict) else {}

    async def quarantine(
        self,
        server_name: str,
        tool_name: str,
        *,
        reason: str = "quarantined via SDK",
        workspace_id: str = "default",
    ) -> dict[str, Any]:
        """Manually quarantine an MCP tool and unregister it from active tools."""
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mcp/pins/{_quote(server_name)}/{_quote(tool_name)}/quarantine",
            body={"reason": reason, "workspace_id": workspace_id},
        )
        return res if isinstance(res, dict) else {}


class AsyncForgeInstallations(Resource):
    """Installed forge apps."""

    async def register(
        self,
        provider: str,
        *,
        external_account: str = "",
        api_base_url: str = "",
        secret_ref_id: str = "",
        webhook_secret_ref_id: str = "",
        secret_value: str | None = None,
        webhook_secret: str | None = None,
        repo_allowlist: list[str] | tuple[str, ...] = (),
        policy: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Register a GitHub App, GitLab, Linear, or Jira forge installation backed by SecretVault."""
        body: dict[str, Any] = {
            "provider": provider,
            "external_account": external_account,
            "api_base_url": api_base_url,
            "secret_ref_id": secret_ref_id,
            "webhook_secret_ref_id": webhook_secret_ref_id,
            "repo_allowlist": list(repo_allowlist),
        }
        if secret_value is not None:
            body["secret_value"] = secret_value
        if webhook_secret is not None:
            body["webhook_secret"] = webhook_secret
        if policy is not None:
            body["policy"] = dict(policy)
        connection = await self._connected()
        res = await connection.http("POST", "/api/forge/installations", body=body)
        return res if isinstance(res, dict) else {}

    async def list(
        self,
        *,
        provider: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List workspace forge installations."""
        import urllib.parse

        qs = f"?limit={max(1, int(limit))}"
        if provider:
            qs += f"&provider={urllib.parse.quote(provider, safe='')}"
        connection = await self._connected()
        res = await connection.http("GET", f"/api/forge/installations{qs}")
        return (
            list(res["installations"])
            if isinstance(res, dict) and isinstance(res.get("installations"), list)
            else []
        )

    async def delete(self, installation_id: str) -> dict[str, Any]:
        """Delete a forge installation and its PR bindings."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "DELETE",
            f"/api/forge/installations/{urllib.parse.quote(installation_id, safe='')}",
        )
        return res if isinstance(res, dict) else {}


class AsyncForgePullRequests(Resource):
    """Pull requests a watchdog keeps healthy."""

    async def attach(
        self,
        installation_id: str,
        repo_full_name: str,
        pr_number: int,
        branch: str,
        *,
        base_branch: str = "main",
        head_sha: str = "",
        repo_path: str = "",
        sandbox_id: str | None = None,
        session_id: str | None = None,
        preview_url: str = "",
        parent_binding_id: str | None = None,
        max_repair_attempts: int = 3,
        max_cost_usd: float = 5.0,
    ) -> dict[str, Any]:
        """Attach a PR/MR on a forge installation to a durable PRWatchdog run."""
        body: dict[str, Any] = {
            "installation_id": installation_id,
            "repo_full_name": repo_full_name,
            "pr_number": int(pr_number),
            "branch": branch,
            "base_branch": base_branch,
            "head_sha": head_sha,
            "repo_path": repo_path,
            "preview_url": preview_url,
            "max_repair_attempts": int(max_repair_attempts),
            "max_cost_usd": float(max_cost_usd),
        }
        if sandbox_id is not None:
            body["sandbox_id"] = sandbox_id
        if session_id is not None:
            body["session_id"] = session_id
        if parent_binding_id is not None:
            body["parent_binding_id"] = parent_binding_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/forge/pr/attach", body=body)
        return res if isinstance(res, dict) else {}

    async def list(
        self,
        *,
        installation_id: str | None = None,
        status: str | None = None,
        parent_binding_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List attached PR/MR forge bindings."""
        import urllib.parse

        params = [f"limit={max(1, int(limit))}"]
        if installation_id:
            params.append(f"installation_id={urllib.parse.quote(installation_id, safe='')}")
        if status:
            params.append(f"status={urllib.parse.quote(status, safe='')}")
        if parent_binding_id:
            params.append(f"parent_binding_id={urllib.parse.quote(parent_binding_id, safe='')}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/forge/pr/bindings?{'&'.join(params)}")
        return list(res["bindings"]) if isinstance(res, dict) and isinstance(res.get("bindings"), list) else []

    async def heal(
        self,
        binding_id: str,
        *,
        post_comment: bool = True,
        update_check_run: bool = True,
    ) -> dict[str, Any]:
        """Trigger live CI evaluation + repair + Check Run/comment posting on a bound PR."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/forge/pr/{urllib.parse.quote(binding_id, safe='')}/heal",
            body={"post_comment": bool(post_comment), "update_check_run": bool(update_check_run)},
        )
        return res if isinstance(res, dict) else {}

    async def rebase_stack(self, binding_id: str) -> dict[str, Any]:
        """Rebase descendant stacked PR bindings onto updated parent branch commits."""
        import urllib.parse

        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/forge/pr/{urllib.parse.quote(binding_id, safe='')}/rebase-stack",
            body={},
        )
        return res if isinstance(res, dict) else {}


class AsyncWebhooks(Resource):
    """Outbound webhook subscriptions."""

    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.dlq = AsyncWebhookDeadLetters(client)

    async def create(
        self,
        url: str,
        *,
        event_types: list[str] | tuple[str, ...] | None = None,
        events: list[str] | tuple[str, ...] = ("*",),
        workspace_id: str = "default",
        secret: str | None = None,
    ) -> dict[str, Any]:
        """Register an outbound signed webhook subscription."""
        connection = await self._connected()
        patterns = list(event_types if event_types is not None else events)
        body: dict[str, Any] = {
            "url": url,
            "event_types": patterns,
            "workspace_id": workspace_id,
        }
        if secret is not None:
            body["secret"] = secret
        res = await connection.http("POST", "/api/webhooks", body=body)
        return res if isinstance(res, dict) else {}

    async def list(self, *, workspace_id: str | None = None) -> list[dict[str, Any]]:
        """List registered outbound webhook subscriptions."""
        import urllib.parse

        connection = await self._connected()
        qs = f"?workspace_id={urllib.parse.quote(workspace_id, safe='')}" if workspace_id else ""
        res = await connection.http("GET", f"/api/webhooks{qs}")
        return list(res.get("webhooks") or ()) if isinstance(res, dict) else []

    async def delete(self, webhook_id: str) -> dict[str, Any]:
        """Delete an outbound webhook subscription by ID."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(webhook_id, safe="")
        res = await connection.http("DELETE", f"/api/webhooks/{encoded}")
        return res if isinstance(res, dict) else {}


class AsyncTriggers(Resource):
    """Triggers that start runs on events."""

    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.dlq = AsyncTriggerDeadLetters(client)

    async def create(
        self,
        name: str,
        *,
        workflow_name: str = "",
        source: str = "generic",
        event_type: str = "*",
        workspace_id: str = "default",
        filter_expr: dict[str, Any] | None = None,
        secret: str | None = None,
    ) -> dict[str, Any]:
        """Register an inbound signed webhook trigger."""
        connection = await self._connected()
        body: dict[str, Any] = {
            "name": name,
            "source": source,
            "event_type": event_type,
            "workflow_name": workflow_name,
            "workspace_id": workspace_id,
            "filter_expr": dict(filter_expr or {}),
        }
        if secret is not None:
            body["secret"] = secret
        res = await connection.http("POST", "/api/triggers", body=body)
        return res if isinstance(res, dict) else {}

    async def delete(self, trigger_id: str) -> dict[str, Any]:
        """Delete an inbound trigger rule by ID."""
        import urllib.parse

        connection = await self._connected()
        encoded = urllib.parse.quote(trigger_id, safe="")
        res = await connection.http("DELETE", f"/api/triggers/{encoded}")
        return res if isinstance(res, dict) else {}


class AsyncA2A(Resource):
    """Agent-to-Agent (A2A) protocol: this Worker's agent and remote ones."""

    async def get_agent_card(self) -> dict[str, Any]:
        """Fetch this OpenProgram instance's public A2A v0.3/v1.0 AgentCard."""
        connection = await self._connected()
        res = await connection.http("GET", "/.well-known/agent-card.json")
        return res if isinstance(res, dict) else {}

    async def send(
        self,
        text: str,
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Send an A2A ``message/send`` RPC call to this instance's ``/a2a`` endpoint."""
        msg: dict[str, Any] = {
            "role": "user",
            "parts": [{"kind": "text", "text": str(text)}],
        }
        if context_id is not None:
            msg["contextId"] = context_id
        if task_id is not None:
            msg["taskId"] = task_id
        params: dict[str, Any] = {"message": msg}
        if metadata is not None:
            params["metadata"] = dict(metadata)
        res = await self._a2a_rpc("message/send", params)
        return res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else (res if isinstance(res, dict) else {})

    async def _a2a_rpc(self, method: str, params: dict[str, Any]) -> Any:
        connection = await self._connected()
        res = await connection.http(
            "POST",
            "/a2a",
            body={
                "jsonrpc": "2.0",
                "id": f"sdk-{uuid.uuid4().hex[:8]}",
                "method": method,
                "params": params,
            },
        )
        if isinstance(res, dict) and res.get("error") is not None:
            err = res["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            code = str(err.get("code") or "a2a_rpc_error") if isinstance(err, dict) else "a2a_rpc_error"
            raise RequestError(str(msg or "A2A RPC error"), status=400, code=code, payload=res)
        return res

    async def _stream_a2a_sse(self, method: str, params: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        import json
        import time
        import httpx
        from openprogram.state.trace_context import current_traceparent

        connection = await self._connected()
        url = f"{connection.endpoint.origin.rstrip('/')}/a2a"
        hdrs = {
            "Authorization": f"Bearer {connection.endpoint.token}",
            "Accept": "text/event-stream",
        }
        if tp := current_traceparent():
            hdrs["traceparent"] = tp
        req = {
            "jsonrpc": "2.0",
            "id": f"sdk-{uuid.uuid4().hex[:8]}",
            "method": method,
            "params": params,
        }
        deadline = time.monotonic() + 120.0
        events_seen = 0
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(None, connect=10.0),
            follow_redirects=False,
        ) as client:
            async with client.stream("POST", url, headers=hdrs, json=req) as resp:
                if resp.status_code >= 400:
                    body = await resp.aread()
                    raise RequestError(
                        f"A2A stream HTTP {resp.status_code}: {body.decode('utf-8', errors='replace')[:256]}",
                        status=resp.status_code,
                        code="a2a_stream_http_error",
                    )
                async for line in resp.aiter_lines():
                    if time.monotonic() > deadline:
                        raise RequestError("A2A stream exceeded timeout", status=504, code="a2a_stream_timeout")
                    if len(line.encode("utf-8")) > 1_048_576:
                        raise RequestError("A2A SSE frame exceeded size limit", status=502, code="a2a_stream_frame_too_large")
                    clean = line.strip()
                    if not clean.startswith("data:"):
                        continue
                    data_str = clean[5:].strip()
                    if not data_str:
                        continue
                    events_seen += 1
                    if events_seen > 10_000:
                        raise RequestError("A2A stream exceeded event limit", status=502, code="a2a_stream_overflow")
                    try:
                        parsed = json.loads(data_str)
                    except ValueError as exc:
                        raise RequestError(f"invalid A2A SSE JSON frame: {exc}", status=502, code="a2a_stream_parse_error") from exc
                    if isinstance(parsed, dict):
                        if parsed.get("error") is not None:
                            err = parsed["error"]
                            msg = err.get("message") if isinstance(err, dict) else str(err)
                            code = str(err.get("code") or "a2a_rpc_error") if isinstance(err, dict) else "a2a_rpc_error"
                            raise RequestError(str(msg or "A2A stream error"), status=400, code=code, payload=parsed)
                        if "result" in parsed and isinstance(parsed["result"], dict):
                            yield parsed["result"]

    async def stream(
        self,
        text: str,
        *,
        context_id: str | None = None,
        task_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> AsyncIterator[dict[str, Any]]:
        """Stream A2A ``message/stream`` status/artifact events as async dicts."""
        msg: dict[str, Any] = {
            "role": "user",
            "parts": [{"kind": "text", "text": str(text)}],
        }
        if context_id is not None:
            msg["contextId"] = context_id
        if task_id is not None:
            msg["taskId"] = task_id
        params: dict[str, Any] = {"message": msg}
        if metadata is not None:
            params["metadata"] = dict(metadata)
        async for ev_item in self._stream_a2a_sse("message/stream", params):
            yield ev_item

    async def resubscribe(self, task_id: str) -> AsyncIterator[dict[str, Any]]:
        """Resubscribe to SSE events for an active A2A task (``tasks/resubscribe``)."""
        async for ev_item in self._stream_a2a_sse("tasks/resubscribe", {"id": task_id}):
            yield ev_item

    async def set_push_config(
        self,
        task_id: str,
        push_notification_config: dict[str, Any],
    ) -> dict[str, Any]:
        """Configure webhook push notifications for an A2A task."""
        res = await self._a2a_rpc(
            "tasks/pushNotificationConfig/set",
            {"id": task_id, "pushNotificationConfig": dict(push_notification_config)},
        )
        return res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else (res if isinstance(res, dict) else {})

    async def get_push_config(
        self,
        task_id: str,
        *,
        config_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch an A2A task push notification configuration."""
        params: dict[str, Any] = {"id": task_id}
        if config_id is not None:
            params["pushNotificationConfigId"] = config_id
        res = await self._a2a_rpc("tasks/pushNotificationConfig/get", params)
        return res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else (res if isinstance(res, dict) else {})

    async def list_push_configs(self, task_id: str) -> list[dict[str, Any]]:
        """List push notification configurations for an A2A task."""
        res = await self._a2a_rpc("tasks/pushNotificationConfig/list", {"id": task_id})
        if isinstance(res, dict):
            inner = res.get("result")
            if isinstance(inner, list):
                return list(inner)
            if isinstance(inner, dict) and isinstance(inner.get("configs"), list):
                return list(inner["configs"])
        return []

    async def delete_push_config(self, task_id: str, config_id: str) -> dict[str, Any]:
        """Delete an A2A task push notification configuration."""
        res = await self._a2a_rpc(
            "tasks/pushNotificationConfig/delete",
            {"id": task_id, "pushNotificationConfigId": config_id},
        )
        return res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else (res if isinstance(res, dict) else {})

    async def get_task(self, task_id: str) -> dict[str, Any]:
        """Fetch one A2A task by ``task_id``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/a2a/tasks/{_quote(task_id)}")
        return res.get("task") if isinstance(res, dict) and isinstance(res.get("task"), dict) else (res if isinstance(res, dict) else {})

    async def list_tasks(
        self,
        *,
        context_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """List workspace-scoped A2A tasks."""
        qs = [f"limit={int(limit)}"]
        if context_id is not None:
            qs.append(f"context_id={_quote(context_id)}")
        if status is not None:
            qs.append(f"status={_quote(status)}")
        connection = await self._connected()
        res = await connection.http("GET", f"/api/a2a/tasks?{'&'.join(qs)}")
        if isinstance(res, dict) and isinstance(res.get("tasks"), list):
            return list(res["tasks"])
        return []

    async def cancel_task(self, task_id: str) -> dict[str, Any]:
        """Cancel an active A2A task."""
        connection = await self._connected()
        res = await connection.http("POST", f"/api/a2a/tasks/{_quote(task_id)}/cancel", body={})
        return res.get("task") if isinstance(res, dict) and isinstance(res.get("task"), dict) else (res if isinstance(res, dict) else {})

    async def discover_remote(self, base_url: str) -> dict[str, Any]:
        """Discover an external A2A agent card via SSRF-checked server discovery."""
        connection = await self._connected()
        res = await connection.http("POST", "/api/a2a/remote/discover", body={"base_url": base_url})
        return res.get("card") if isinstance(res, dict) and isinstance(res.get("card"), dict) else (res if isinstance(res, dict) else {})

    async def invoke_remote(
        self,
        agent_url: str,
        text: str,
        *,
        context_id: str | None = None,
    ) -> dict[str, Any]:
        """Invoke a remote A2A agent endpoint via SSRF-checked server proxy."""
        body: dict[str, Any] = {"agent_url": agent_url, "text": text}
        if context_id is not None:
            body["context_id"] = context_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/a2a/remote/send", body=body)
        return res.get("result") if isinstance(res, dict) and isinstance(res.get("result"), dict) else (res if isinstance(res, dict) else {})


class AsyncMCP(Resource):
    """MCP elicitations waiting for an answer."""

    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.pins = AsyncMCPPins(client)

    async def list_elicitations(self) -> list[dict[str, Any]]:
        """List pending client-side MCP elicitation prompts."""
        connection = await self._connected()
        res = await connection.http("GET", "/api/mcp/elicitations")
        if isinstance(res, dict) and isinstance(res.get("elicitations"), list):
            return list(res["elicitations"])
        return []

    async def respond_elicitation(
        self,
        elicitation_id: str,
        action: str,
        *,
        content: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Resolve a pending MCP elicitation prompt (accept / decline / cancel)."""
        body: dict[str, Any] = {"action": action}
        if content is not None:
            body["content"] = dict(content)
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/mcp/elicitations/{_quote(elicitation_id)}/respond",
            body=body,
        )
        return res if isinstance(res, dict) else {}


class AsyncWatchdogRuns(Resource):
    """Pull-request watchdog runs."""

    async def create(
        self,
        repo_path: str,
        branch: str,
        *,
        base_branch: str = "main",
        pr_number: int | None = None,
        workspace_id: str | None = None,
        max_repair_attempts: int = 3,
        max_cost_usd: float = 5.0,
    ) -> dict[str, Any]:
        """Create an autonomous PR watchdog run via ``POST /api/pr-watchdog/runs``."""
        body: dict[str, Any] = {
            "repo_path": repo_path,
            "branch": branch,
            "base_branch": base_branch,
            "max_repair_attempts": int(max_repair_attempts),
            "max_cost_usd": float(max_cost_usd),
        }
        if pr_number is not None:
            body["pr_number"] = int(pr_number)
        if workspace_id is not None:
            body["workspace_id"] = workspace_id
        connection = await self._connected()
        res = await connection.http("POST", "/api/pr-watchdog/runs", body=body)
        return res if isinstance(res, dict) else {}

    async def list(self, *, limit: int = 50) -> dict[str, Any]:
        """List PR watchdog runs via ``GET /api/pr-watchdog/runs``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/pr-watchdog/runs?limit={int(limit)}")
        return res if isinstance(res, dict) else {}

    async def get(self, run_id: str) -> dict[str, Any]:
        """Retrieve one PR watchdog run via ``GET /api/pr-watchdog/runs/{run_id}``."""
        connection = await self._connected()
        res = await connection.http("GET", f"/api/pr-watchdog/runs/{_quote(run_id)}")
        return res if isinstance(res, dict) else {}

    async def evaluate(self, run_id: str) -> dict[str, Any]:
        """Evaluate and optionally trigger self-repair for a PR watchdog run."""
        connection = await self._connected()
        res = await connection.http("POST", f"/api/pr-watchdog/runs/{_quote(run_id)}/evaluate", body={})
        return res if isinstance(res, dict) else {}


class AsyncForge(Resource):
    """Code forge integrations (GitHub, GitLab, Linear)."""

    def __init__(self, client: Any) -> None:
        super().__init__(client)
        self.installations = AsyncForgeInstallations(client)
        self.prs = AsyncForgePullRequests(client)

    async def sync_linear_issue(
        self,
        installation_id: str,
        issue_id: str,
        *,
        prompt: str = "",
        preview_url: str = "",
        update_state_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a bounded solver run for a Linear issue & sync comment/state back."""
        import urllib.parse

        body: dict[str, Any] = {"prompt": prompt, "preview_url": preview_url}
        if update_state_id is not None:
            body["update_state_id"] = update_state_id
        connection = await self._connected()
        res = await connection.http(
            "POST",
            f"/api/forge/linear/{urllib.parse.quote(installation_id, safe='')}/issues/{urllib.parse.quote(issue_id, safe='')}/sync",
            body=body,
        )
        return res if isinstance(res, dict) else {}


__all__ = ["AsyncA2A", "AsyncForge", "AsyncForgeInstallations", "AsyncForgePullRequests", "AsyncMCP", "AsyncMCPPins", "AsyncTriggerDeadLetters", "AsyncTriggers", "AsyncWatchdogRuns", "AsyncWebhookDeadLetters", "AsyncWebhooks"]
