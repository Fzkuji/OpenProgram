"""Unit tests for Wave 5E: Dynamic MCP, ACP, and Channel scaling."""
from __future__ import annotations

import asyncio
import io
import json
import threading
import time

import pytest
from types import SimpleNamespace

from openprogram.extensions.mcp import client as mcp_client
from openprogram.extensions.mcp import registry as mcp_registry
from openprogram.extensions.mcp.config import LOCAL, MCPServerConfig
from openprogram.interfaces.acp.jsonrpc import Connection as ACPConnection
from openprogram.interfaces.acp.server import ACPServer, _Session as ACPSession
from openprogram.interfaces.channels.base import Channel
from openprogram.interfaces.channels.inbound._message import ChannelMessage
from openprogram.interfaces.channels.inbound import _conversation as ch_conv


def test_mcp_log_history_thread_safety():
    orig_history = list(mcp_client._log_history)
    try:
        mcp_client._log_history.clear()

        async def _writer(worker_id: int) -> None:
            for idx in range(25):
                params = SimpleNamespace(level="info", logger="w", data={"w": worker_id, "i": idx})
                await mcp_client._handle_log_notification(f"srv-{worker_id}", params)

        async def _scenario() -> None:
            await asyncio.gather(*(_writer(w) for w in range(4)))

        asyncio.run(_scenario())
        snap = mcp_client.get_log_history()
        assert len(snap) == 100
        assert isinstance(snap, list)
    finally:
        with mcp_client._log_history_lock:
            mcp_client._log_history[:] = orig_history


def test_mcp_refresh_tools_and_stop_idle_servers(monkeypatch):
    async def _scenario() -> None:
        cfg = MCPServerConfig(name="dyn-srv", type=LOCAL, command="echo")
        cli = mcp_client.MCPClient(cfg)
        tool_a = SimpleNamespace(name="alpha", description="A", inputSchema={})
        tool_b = SimpleNamespace(name="beta", description="B", inputSchema={})

        class _FakeSession:
            def __init__(self) -> None:
                self.calls = 0

            async def list_tools(self):
                self.calls += 1
                return SimpleNamespace(tools=[tool_a, tool_b])

        cli._session = _FakeSession()
        seen_names: list[list[str]] = []
        cli.on_tools_changed(lambda tools: seen_names.append([t.name for t in tools]))

        updated = await cli.refresh_tools()
        assert [t.name for t in updated] == ["alpha", "beta"]
        assert seen_names == [["alpha", "beta"]]

        # An idle server is stopped and stays listed; an active one keeps running.
        active_cfg = MCPServerConfig(name="active-srv", type=LOCAL, command="echo")
        active_cli = mcp_client.MCPClient(active_cfg)
        active_cli._session = _FakeSession()
        active_cli.touch()

        cli.last_used_at = time.monotonic() - 120.0
        stopped: list[str] = []

        async def _fake_end():
            stopped.append("dyn-srv")
            cli._session = None

        monkeypatch.setattr(cli, "_end_supervisor", _fake_end)
        monkeypatch.setitem(mcp_registry._clients, "dyn-srv", cli)
        monkeypatch.setitem(mcp_registry._clients, "active-srv", active_cli)
        monkeypatch.setitem(mcp_registry._registered_tool_names, "dyn-srv", [])
        monkeypatch.setitem(mcp_registry._registered_tool_names, "active-srv", [])
        monkeypatch.setattr(mcp_registry, "signal", lambda *_args: None)

        assert await mcp_registry.stop_idle_servers(60.0) == ["dyn-srv"]
        assert stopped == ["dyn-srv"]
        assert mcp_registry._clients["dyn-srv"].standby and not cli.is_ready
        assert [t.name for t in cli.tools] == ["alpha", "beta"]
        assert active_cli.is_ready

        # Inflight calls protect server even if idle threshold elapsed
        active_cli.last_used_at = time.monotonic() - 120.0
        active_cli._inflight_calls = 1
        assert await mcp_registry.stop_idle_servers(60.0) == []
        mcp_registry._clients.pop("active-srv", None)
        mcp_registry._registered_tool_names.pop("active-srv", None)

    asyncio.run(_scenario())


def test_mcp_first_boot_transient_retry(monkeypatch):
    async def _scenario() -> None:
        cfg = MCPServerConfig(name="flaky-srv", type=LOCAL, command="echo")
        cli = mcp_client.MCPClient(cfg, first_boot_transient_retries=1, reconnect_backoff_s=0.0)
        attempts = {"n": 0}

        async def _fake_run_local() -> None:
            attempts["n"] += 1
            if attempts["n"] == 1:
                raise ConnectionError("transient boot hiccup")
            cli._session = SimpleNamespace()
            cli._session_generation += 1
            cli._ready.set()
            cli._shutdown.set()

        monkeypatch.setattr(cli, "_run_local", _fake_run_local)
        await cli.start()
        await cli.stop()
        assert attempts["n"] == 2
        assert cli.error is None

    asyncio.run(_scenario())


def test_acp_jsonrpc_uses_bounded_executor_and_shuts_down():
    payload = "\n".join(
        json.dumps({"jsonrpc": "2.0", "id": idx, "method": "ping", "params": {"idx": idx}})
        for idx in range(6)
    ) + "\n"
    reader = io.StringIO(payload)
    writer = io.StringIO()
    seen_threads: set[str] = set()
    lock = threading.Lock()
    active = {"cur": 0, "peak": 0}
    gate = threading.Event()

    def _handler(_method: str, params: dict):
        with lock:
            active["cur"] += 1
            active["peak"] = max(active["peak"], active["cur"])
            seen_threads.add(threading.current_thread().name)
        gate.wait(timeout=0.02)
        with lock:
            active["cur"] -= 1
        return {"echo": params["idx"]}

    conn = ACPConnection(reader, writer, _handler, max_workers=2)
    conn.serve_forever()
    gate.set()

    lines = [json.loads(ln) for ln in writer.getvalue().splitlines() if ln.strip()]
    assert len(lines) == 6
    assert active["peak"] <= 2
    assert all(name.startswith("acp-rpc") for name in seen_threads)


def test_channel_command_verb_uses_isolated_control_pool():
    cmd_threads: list[str] = []
    cmd_done = threading.Event()
    turn_threads: list[str] = []
    turn_gate = threading.Event()
    turn_started = threading.Event()

    class _TestCmdChannel(Channel):
        platform_id = "cmdch"

        def run(self, stop: threading.Event) -> None:
            stop.wait(timeout=0.05)

        def _dispatch_and_reply(self, ch_msg, ticket=None, saved=None) -> None:
            tname = threading.current_thread().name
            if ch_msg.text.startswith("/answer"):
                cmd_threads.append(tname)
                cmd_done.set()
            else:
                turn_threads.append(tname)
                turn_started.set()
                turn_gate.wait(timeout=2.0)

    adapter = _TestCmdChannel("acc-cmd", max_dispatch_workers=1)
    try:
        adapter.handle_inbound(ChannelMessage(chat_id="c1", text="start turn"))
        assert turn_started.wait(timeout=1.0)
        # Even while the sole turn worker is blocked, /answer runs on the isolated command pool.
        adapter.handle_inbound(ChannelMessage(chat_id="c1", text="/answer yes"))
        assert cmd_done.wait(timeout=1.0)
        assert cmd_threads[0].startswith("channel-cmd-")
        assert turn_threads[0].startswith("channel-dispatch-")
    finally:
        turn_gate.set()
        adapter.shutdown_executor(wait=True)


def test_acp_follow_wakes_immediately_on_session_event():
    srv = ACPServer(reader=io.StringIO(), writer=io.StringIO())
    sess = ACPSession("s1", "/tmp")

    class _FakeStore:
        def __init__(self) -> None:
            self.calls = 0

        def get_execution(self, _execution_id: str):
            self.calls += 1
            if self.calls == 1:
                # Signal wake_event after _follow cleared it at loop start so wait returns immediately.
                srv._on_event(sess, {"type": "ping"})
                return SimpleNamespace(status="running", status_version=1, reason_code=None)
            return None

        def ending_owed(self, _execution_id: str):
            return None

    store = _FakeStore()
    started = time.monotonic()
    rec, msg = srv._follow(sess, store, "exec-1")
    elapsed = time.monotonic() - started
    assert rec is None and msg is None
    assert store.calls == 2
    assert elapsed < 0.08


def test_channel_bounded_executor_and_condition_slot_wakeup(monkeypatch):
    done = threading.Event()
    dispatched: list[str] = []
    lock = threading.Lock()

    class _TestChannel(Channel):
        platform_id = "testch"

        def run(self, stop: threading.Event) -> None:
            stop.wait(timeout=0.05)

        def _dispatch_and_reply(self, ch_msg, ticket=None, saved=None) -> None:
            with lock:
                dispatched.append(ch_msg.text)
                if len(dispatched) == 4:
                    done.set()

    adapter = _TestChannel("acc1", max_dispatch_workers=2)
    try:
        for idx in range(4):
            adapter.handle_inbound(
                ChannelMessage(chat_id=f"c{idx}", text=f"hello-{idx}"),
            )
        assert done.wait(timeout=2.0)
        assert sorted(dispatched) == ["hello-0", "hello-1", "hello-2", "hello-3"]
    finally:
        adapter.shutdown_executor(wait=True)

    # Run-slot wakeup wakes waiting caller immediately when Condition is notified.
    state = {"calls": 0}
    from openprogram.runtime.conversation.run_control import run_slot as real_run_slot

    def _fake_reserve(_key: str, _owner: str, *, lock_wait: float = 0.0) -> bool:
        state["calls"] += 1
        if state["calls"] == 1:
            # Schedule notification on adapter's pool (production internals) to wake immediately.
            notifier = _TestChannel("notify")
            try:
                notifier._get_dispatch_executor().submit(
                    lambda: (threading.Event().wait(0.01), ch_conv.notify_run_slot_released("s1"))
                )
            finally:
                notifier.shutdown_executor(wait=False)
            return False
        return True

    monkeypatch.setattr(real_run_slot, "reserve", _fake_reserve)

    started = time.monotonic()
    assert ch_conv._reserve_run_slot("s1", "owner-1", wait_seconds=2.0) is True
    elapsed = time.monotonic() - started
    assert state["calls"] == 2
    assert elapsed < 0.3


def test_restart_starts_a_configured_server_that_is_not_loaded(monkeypatch):
    cfg = MCPServerConfig(name="lost-srv", type=LOCAL, command="echo", enabled=False)
    monkeypatch.setattr(mcp_registry, "load_configs", lambda **_kw: [cfg])
    monkeypatch.setattr(mcp_registry, "signal", lambda *_args: None)

    async def _scenario() -> None:
        async def _no_prompts() -> None:
            return None

        monkeypatch.setattr(mcp_registry, "_sync_prompts", _no_prompts)
        try:
            assert (await mcp_registry.restart_server("lost-srv"))["name"] == "lost-srv"
            assert "lost-srv" in mcp_registry._clients
            with pytest.raises(KeyError):
                await mcp_registry.restart_server("never-configured")
        finally:
            mcp_registry._clients.pop("lost-srv", None)
            mcp_registry._registered_tool_names.pop("lost-srv", None)

    asyncio.run(_scenario())
