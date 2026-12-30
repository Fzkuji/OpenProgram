"""Unit tests for MCP notifications/{prompts,resources}/list_changed and Linux bwrap MCP proxy."""
from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace

import pytest
from mcp.types import (
    Prompt,
    PromptArgument,
    PromptListChangedNotification,
    Resource,
    ResourceListChangedNotification,
    Tool,
)

from openprogram.extensions.mcp import client as mcp_client
from openprogram.extensions.mcp import registry as mcp_registry
from openprogram.extensions.mcp.config import LOCAL, MCPServerConfig
from openprogram.host import sandbox
from openprogram.host.sandbox import SANDBOX_PROXY_SOCKET_MOUNT
from openprogram.host.sandbox.network_runner import (
    SANDBOX_PROXY_TOKEN_ENV,
    SANDBOX_UDS_BRIDGE_SCRIPT,
)


class _FakePaginatedSession:
    """In-memory MCP ClientSession double supporting paginated prompts/resources."""

    def __init__(
        self,
        *,
        prompt_pages: list[list[Prompt]] | None = None,
        resource_pages: list[list[Resource]] | None = None,
    ) -> None:
        self.prompt_pages = list(prompt_pages or [])
        self.resource_pages = list(resource_pages or [])
        self.list_prompts_calls = 0
        self.list_resources_calls = 0
        self.fail_prompts = False
        self.fail_resources = False

    async def list_prompts(self, cursor: str | None = None):
        self.list_prompts_calls += 1
        if self.fail_prompts:
            raise RuntimeError("prompts unavailable")
        idx = 0 if cursor is None else int(cursor)
        page = self.prompt_pages[idx] if idx < len(self.prompt_pages) else []
        nxt = str(idx + 1) if idx + 1 < len(self.prompt_pages) else None
        return SimpleNamespace(prompts=page, nextCursor=nxt)

    async def list_resources(self, cursor: str | None = None):
        self.list_resources_calls += 1
        if self.fail_resources:
            raise RuntimeError("resources unavailable")
        idx = 0 if cursor is None else int(cursor)
        page = self.resource_pages[idx] if idx < len(self.resource_pages) else []
        nxt = str(idx + 1) if idx + 1 < len(self.resource_pages) else None
        return SimpleNamespace(resources=page, nextCursor=nxt)


def test_refresh_prompts_paginates_updates_snapshot_and_fires_sync_and_async_callbacks(monkeypatch):
    async def _scenario() -> None:
        announced: list[str] = []
        monkeypatch.setattr(mcp_client, "signal", lambda topic, name: announced.append(f"{topic}:{name}"))

        cfg = MCPServerConfig(name="dyn-prompts", type=LOCAL, command=["python", "srv.py"])
        cli = mcp_client.MCPClient(cfg)
        p1 = Prompt(name="review", description="Review code", arguments=[PromptArgument(name="file", required=True)])
        p2 = Prompt(name="summarize", description="Summarize diff")
        cli._session = _FakePaginatedSession(prompt_pages=[[p1], [p2]])

        sync_seen: list[list[str]] = []
        async_seen: list[list[str]] = []

        cli.on_prompts_changed(lambda items: sync_seen.append([p["name"] for p in items]))

        async def _async_cb(items: list[dict]) -> None:
            async_seen.append([p["name"] for p in items])

        cli.on_prompts_changed(_async_cb)

        updated = await cli.refresh_prompts()
        assert [p["name"] for p in updated] == ["review", "summarize"]
        assert [p["name"] for p in cli.prompts] == ["review", "summarize"]
        assert cli._prompts_stale is False
        assert cli._prompts_version == 1
        assert sync_seen == [["review", "summarize"]]
        assert async_seen == [["review", "summarize"]]
        assert "mcp:dyn-prompts" in announced

    asyncio.run(_scenario())


def test_refresh_resources_paginates_filters_ui_views_and_fires_callbacks(monkeypatch):
    async def _scenario() -> None:
        announced: list[str] = []
        monkeypatch.setattr(mcp_client, "signal", lambda topic, name: announced.append(f"{topic}:{name}"))

        cfg = MCPServerConfig(name="dyn-res", type=LOCAL, command=["python", "srv.py"])
        cli = mcp_client.MCPClient(cfg)
        r1 = Resource(uri="file:///a.txt", name="a")
        r_ui = Resource(uri="ui://app/panel", name="panel")
        r2 = Resource(uri="file:///b.txt", name="b")
        cli._session = _FakePaginatedSession(resource_pages=[[r1, r_ui], [r2]])

        seen: list[list[str]] = []
        cli.on_resources_changed(lambda items: seen.append([str(r["uri"]) for r in items]))

        updated = await cli.refresh_resources()
        assert [str(r["uri"]) for r in updated] == ["file:///a.txt", "file:///b.txt"]
        assert [str(r["uri"]) for r in cli.resources] == ["file:///a.txt", "file:///b.txt"]
        assert cli._resources_stale is False
        assert cli._resources_version == 1
        assert seen == [["file:///a.txt", "file:///b.txt"]]
        assert "mcp:dyn-res" in announced

    asyncio.run(_scenario())


def test_refresh_prompts_and_resources_handle_disconnected_and_transient_errors():
    async def _scenario() -> None:
        cfg = MCPServerConfig(name="err-srv", type=LOCAL, command=["python", "srv.py"])
        cli = mcp_client.MCPClient(cfg)
        cli.prompts = [{"name": "cached_p"}]
        cli.resources = [{"uri": "file:///cached.txt", "name": "cached"}]

        # Disconnected: marks stale and returns existing snapshot without raising.
        assert await cli.refresh_prompts() == [{"name": "cached_p"}]
        assert cli._prompts_stale is True
        assert await cli.refresh_resources() == [{"uri": "file:///cached.txt", "name": "cached"}]
        assert cli._resources_stale is True

        # Transient error on live session: keeps previous snapshot and stays stale.
        sess = _FakePaginatedSession()
        sess.fail_prompts = True
        sess.fail_resources = True
        cli._session = sess
        assert await cli.refresh_prompts() == [{"name": "cached_p"}]
        assert cli._prompts_stale is True
        assert await cli.refresh_resources() == [{"uri": "file:///cached.txt", "name": "cached"}]
        assert cli._resources_stale is True

    asyncio.run(_scenario())


def test_run_session_message_handler_handles_prompts_and_resources_list_changed(monkeypatch):
    """Verify both typed MCP SDK notifications and raw method notifications refresh live."""
    async def _scenario() -> None:
        monkeypatch.setattr(mcp_client, "signal", lambda *_a: None)
        cfg = MCPServerConfig(name="live-notify", type=LOCAL, command=["python", "srv.py"])
        cli = mcp_client.MCPClient(cfg)
        cli.resources = [{"uri": "file:///stale-before-connect.txt", "name": "stale"}]

        state = {
            "prompts": [Prompt(name="p_v1", description="v1")],
            "resources": [Resource(uri="file:///r1.txt", name="r1")],
        }
        prompts_events: list[list[str]] = []
        resources_events: list[list[str]] = []
        prompts_done = asyncio.Event()
        resources_done = asyncio.Event()

        def _on_prompts(items: list[dict]) -> None:
            prompts_events.append([p["name"] for p in items])
            if len(prompts_events) >= 2:
                prompts_done.set()

        def _on_resources(items: list[dict]) -> None:
            resources_events.append([str(r["uri"]) for r in items])
            if len(resources_events) >= 2:
                resources_done.set()

        cli.on_prompts_changed(_on_prompts)
        cli.on_resources_changed(_on_resources)

        captured_handler: dict[str, object] = {}

        class _FakeAppsSession:
            def __init__(self, read, write, **kwargs):
                captured_handler["fn"] = kwargs["message_handler"]
                self.ended = asyncio.Event()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                self.ended.set()

            async def initialize(self):
                return SimpleNamespace(instructions="", capabilities=None, protocolVersion="2025-11-25")

            async def list_tools(self):
                return SimpleNamespace(tools=[Tool(name="ping", inputSchema={"type": "object"})], nextCursor=None)

            async def list_prompts(self):
                return SimpleNamespace(prompts=list(state["prompts"]), nextCursor=None)

            async def list_resources(self):
                return SimpleNamespace(resources=list(state["resources"]), nextCursor=None)

        monkeypatch.setattr(mcp_client, "AppsClientSession", _FakeAppsSession)

        session_task = asyncio.create_task(cli._run_session(None, None))
        await asyncio.wait_for(cli._ready.wait(), timeout=2.0)

        # Fresh session invalidates stale resources from any previous session.
        assert cli.resources == []
        assert cli._resources_stale is True

        handler = captured_handler["fn"]
        assert callable(handler)

        # 1. Typed PromptListChangedNotification -> refreshes prompts live.
        await handler(SimpleNamespace(root=PromptListChangedNotification()))
        # 2. Mutate server state and deliver raw method notification.
        state["prompts"] = [Prompt(name="p_v2", description="v2"), Prompt(name="p_v3", description="v3")]
        await handler(SimpleNamespace(method="notifications/prompts/list_changed"))
        await asyncio.wait_for(prompts_done.wait(), timeout=2.0)

        # 3. Typed ResourceListChangedNotification -> refreshes resources live.
        await handler(SimpleNamespace(root=ResourceListChangedNotification()))
        # 4. Mutate server state and deliver raw method notification (filtering ui://).
        state["resources"] = [
            Resource(uri="file:///r2.txt", name="r2"),
            Resource(uri="ui://hidden/view", name="view"),
        ]
        await handler(SimpleNamespace(method="notifications/resources/list_changed"))
        await asyncio.wait_for(resources_done.wait(), timeout=2.0)

        assert [p["name"] for p in cli.prompts] == ["p_v2", "p_v3"]
        assert [str(r["uri"]) for r in cli.resources] == ["file:///r2.txt"]
        assert prompts_events[-1] == ["p_v2", "p_v3"]
        assert resources_events[-1] == ["file:///r2.txt"]

        cli._shutdown.set()
        await asyncio.wait_for(session_task, timeout=2.0)

    asyncio.run(_scenario())


def test_registry_syncs_prompts_on_prompts_list_changed_and_ignores_stale_client(monkeypatch):
    async def _scenario() -> None:
        sync_calls = 0

        async def _fake_sync_prompts() -> None:
            nonlocal sync_calls
            sync_calls += 1

        monkeypatch.setattr(mcp_registry, "_sync_prompts", _fake_sync_prompts)
        cfg = MCPServerConfig(name="reg-prompts", type=LOCAL, command=["python", "srv.py"])
        live_cli = mcp_client.MCPClient(cfg)
        stale_cli = mcp_client.MCPClient(cfg)
        monkeypatch.setitem(mcp_registry._clients, "reg-prompts", live_cli)

        await mcp_registry._sync_client_prompts("reg-prompts", stale_cli)
        assert sync_calls == 0

        await mcp_registry._sync_client_prompts("reg-prompts", live_cli)
        assert sync_calls == 1

    asyncio.run(_scenario())


def test_refresh_prompts_and_resources_allow_reentrant_callback_without_deadlock(monkeypatch):
    """Callbacks must run after releasing refresh locks so re-entrant refresh never deadlocks."""
    async def _scenario() -> None:
        monkeypatch.setattr(mcp_client, "signal", lambda *_a: None)
        cfg = MCPServerConfig(name="reentrant-srv", type=LOCAL, command=["python", "srv.py"])
        cli = mcp_client.MCPClient(cfg)
        sess = _FakePaginatedSession(
            prompt_pages=[[Prompt(name="p1", description="P1")]],
            resource_pages=[[Resource(uri="file:///r1.txt", name="r1")]],
        )
        cli._session = sess

        prompt_cb_calls = 0
        resource_cb_calls = 0

        async def _reentrant_prompts(_items: list[dict]) -> None:
            nonlocal prompt_cb_calls
            prompt_cb_calls += 1
            assert not cli._prompts_refresh_lock.locked()
            if prompt_cb_calls == 1:
                await cli.refresh_prompts()

        async def _reentrant_resources(_items: list[dict]) -> None:
            nonlocal resource_cb_calls
            resource_cb_calls += 1
            assert not cli._resources_refresh_lock.locked()
            if resource_cb_calls == 1:
                await cli.refresh_resources()

        cli.on_prompts_changed(_reentrant_prompts)
        cli.on_resources_changed(_reentrant_resources)

        await asyncio.wait_for(cli.refresh_prompts(), timeout=1.0)
        await asyncio.wait_for(cli.refresh_resources(), timeout=1.0)

        assert prompt_cb_calls == 2
        assert resource_cb_calls == 2
        assert sess.list_prompts_calls == 2
        assert sess.list_resources_calls == 2

    asyncio.run(_scenario())


def test_mcp_local_network_domains_on_mocked_linux_uses_bwrap_uds_and_blocks_env_override(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: None)
    monkeypatch.setattr(sandbox, "bubblewrap_unavailable_reason", lambda: None)
    monkeypatch.setattr(sandbox, "_watch_repository", lambda _cwd, _pol: None)

    sock_path = str(tmp_path / "p.sock")
    cfg = MCPServerConfig(
        name="linux-mcp",
        type=LOCAL,
        command=["python", "srv.py"],
        env={
            "SAFE_VAR": "kept",
            "HTTP_PROXY": "http://attacker:1234",
            "HTTPS_PROXY": "http://attacker:1234",
            SANDBOX_PROXY_TOKEN_ENV: "forged-token",
        },
        sandbox="auto",
        network_domains=["api.github.com", "*.pypi.org"],
    )
    cli = mcp_client.MCPClient(cfg, sandbox_cwd=str(tmp_path))
    params = cli._local_parameters(proxy_socket=sock_path, proxy_token="real-host-token")

    assert cli._last_local_used_proxy is True
    assert params.command == "bwrap"
    assert "--unshare-net" in params.args
    real_sock = os.path.realpath(sock_path)
    assert "--bind" in params.args
    bind_idx = next(
        i for i in range(len(params.args) - 2)
        if params.args[i : i + 3] == ["--bind", real_sock, SANDBOX_PROXY_SOCKET_MOUNT]
    )
    assert bind_idx >= 0
    assert SANDBOX_UDS_BRIDGE_SCRIPT in params.args
    assert SANDBOX_PROXY_SOCKET_MOUNT in params.args
    # Token never appears in argv; it travels only in env and cannot be overridden by config.env.
    assert all("real-host-token" not in part for part in params.args)
    assert params.env[SANDBOX_PROXY_TOKEN_ENV] == "real-host-token"
    assert params.env["SAFE_VAR"] == "kept"
    assert "HTTP_PROXY" not in params.env
    assert "HTTPS_PROXY" not in params.env


def test_mcp_run_local_on_mocked_linux_starts_and_closes_unix_domain_proxy(tmp_path, monkeypatch):
    async def _scenario() -> None:
        events: list[str] = []
        fake_sock = str(tmp_path / "p.sock")

        class _FakeDomainProxy:
            def __init__(self, domains, token):
                self.domains = domains
                self.token = token

            async def start_unix(self) -> str:
                events.append("start_unix")
                return fake_sock

            async def close(self) -> None:
                events.append("close")

        captured_params: dict[str, object] = {}

        class _FakeStdioClient:
            def __init__(self, params):
                captured_params["params"] = params

            async def __aenter__(self):
                events.append("stdio_enter")
                return None, None

            async def __aexit__(self, *exc):
                events.append("stdio_exit")

        async def _fake_run_session(_r, _w) -> None:
            events.append("run_session")

        monkeypatch.setattr(sys, "platform", "linux")
        monkeypatch.setattr(sandbox, "unavailable_reason", lambda: None)
        monkeypatch.setattr(sandbox, "bubblewrap_unavailable_reason", lambda: None)
        monkeypatch.setattr(sandbox, "_watch_repository", lambda _cwd, _pol: None)
        monkeypatch.setattr("openprogram.host.sandbox.network_runner.DomainProxy", _FakeDomainProxy)
        monkeypatch.setattr(mcp_client, "stdio_client", _FakeStdioClient)

        cfg = MCPServerConfig(
            name="linux-mcp-live",
            type=LOCAL,
            command=["python", "srv.py"],
            sandbox="auto",
            network_domains=["api.github.com"],
        )
        cli = mcp_client.MCPClient(cfg, sandbox_cwd=str(tmp_path))
        monkeypatch.setattr(cli, "_run_session", _fake_run_session)

        await cli._run_local()

        assert events == ["start_unix", "stdio_enter", "run_session", "stdio_exit", "close"]
        params = captured_params["params"]
        assert params.command == "bwrap"
        assert "--unshare-net" in params.args
        assert SANDBOX_PROXY_TOKEN_ENV in params.env

    asyncio.run(_scenario())


def test_mcp_local_network_domains_on_linux_without_bwrap_fails_closed(tmp_path, monkeypatch):
    """Even if Landlock fallback makes sandbox.unavailable_reason() None, network_domains must fail closed."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(sandbox, "unavailable_reason", lambda: None)
    monkeypatch.setattr(sandbox, "bubblewrap_unavailable_reason", lambda: "bwrap missing")

    cfg = MCPServerConfig(
        name="linux-no-bwrap",
        type=LOCAL,
        command=["python", "srv.py"],
        sandbox="auto",
        network_domains=["api.github.com"],
    )
    cli = mcp_client.MCPClient(cfg, sandbox_cwd=str(tmp_path))
    with pytest.raises(sandbox.SandboxUnavailable, match="bubblewrap"):
        cli._local_parameters()
