"""Wave 27F Adversarial Red-Team Tests across Waves 27A–27D."""
from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Any

from fastapi import FastAPI
import httpx
import pytest

from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.routes.identity import mesh_fabric as _routes_mesh_fabric
from openprogram.models.providers.types import (
    AgentTool,
    AgentToolResult,
    AssistantMessage,
    EventDone,
    EventError,
    EventStart,
    Model,
    TextContent,
    ToolCall,
    UserMessage,
)
from openprogram.operations.mesh.approval_bridge import reset_mesh_approval_bridge
from openprogram.operations.mesh.coordinator import MeshCoordinator, reset_mesh_coordinator
from openprogram.operations.mesh.lan_discovery import reset_mesh_lan_discovery
from openprogram.operations.mesh.p2p_udp import (
    _MAGIC,
    _PKT_DATA,
    _PKT_KEEPALIVE,
    _PKT_KEEPALIVE_ACK,
    _VERSION,
    P2PUDPTransport,
    _decode_packet,
    _DirectPeerRoute,
    _encode_packet,
)
from openprogram.operations.mesh.relay_rpc import MeshRelayRpcChannel
from openprogram.operations.mesh.relay_tunnel import MeshRelayBroker
from openprogram.operations.worker.control_plane_daemons import ControlPlaneDaemons
from openprogram.runtime.agent.loop import agent_loop
from openprogram.runtime.agent.loop.text_tool_calls import read_written_calls
from openprogram.runtime.agent.loop.types import AgentContext, AgentLoopConfig
from openprogram.state.backend_adapter import PostgresStateAdapter
from openprogram.state.mesh_state import ALL_PEER_PERMISSIONS, MeshStateStore, reset_mesh_state_store
from openprogram.state.relational import RelationalStore, _read_float_env
from tests.unit.state.test_wave27b_relational_ha_retry_and_sqlite_tuning import (
    _FaultInjectingPgPool,
    _FaultyMockPgConn,
    _FlakySqliteConn,
    _PgErrorWithState,
)


@pytest.fixture(autouse=True)
def _isolated_wave27f_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import openprogram.operations.mesh.p2p_nat as p2p_nat
    import openprogram.state.paths as paths

    home = tmp_path / "home"
    home.mkdir(parents=True, exist_ok=True)
    state = home / ".openprogram"
    state.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(state))
    monkeypatch.setattr(paths, "get_state_dir", lambda: state)
    monkeypatch.setattr(p2p_nat, "default_stun_servers", lambda: ())
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_mesh_approval_bridge()
    yield
    reset_mesh_lan_discovery()
    reset_mesh_coordinator()
    reset_mesh_state_store()
    reset_mesh_approval_bridge()


def _make_p2p_node(tmp_path: Path, name: str, mesh_id: str) -> dict[str, Any]:
    st = MeshStateStore(db_path=tmp_path / f"{mesh_id}_{name}.db")
    nid = st.update_identity(display_name=name, mesh_id=mesh_id).node_id
    coord = MeshCoordinator(store=st)
    rpc = MeshRelayRpcChannel(node_id=nid, mesh_id=mesh_id, broker=MeshRelayBroker(), store=st)
    coord.set_relay_rpc(rpc)
    p2p = P2PUDPTransport(rpc, auto_dcutr=False, gossip_cooldown_s=5.0)
    rpc.attach_p2p_transport(p2p)
    return {"st": st, "nid": nid, "coord": coord, "rpc": rpc, "p2p": p2p}


def _pair(a: dict[str, Any], b: dict[str, Any], mesh_id: str) -> None:
    a["st"].upsert_peer(
        node_id=b["nid"], mesh_id=mesh_id, display_name=b["nid"], routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS), status="online",
    )
    b["st"].upsert_peer(
        node_id=a["nid"], mesh_id=mesh_id, display_name=a["nid"], routes=(),
        permissions=tuple(ALL_PEER_PERMISSIONS), status="online",
    )
    a["rpc"].register_peer_key(b["nid"], b["rpc"].crypto.public_key_b64)
    b["rpc"].register_peer_key(a["nid"], a["rpc"].crypto.public_key_b64)


# ---------------------------------------------------------------------------
# 1. P2P UDP, Multipath, Gossip, NAT Roaming & REST Input Hardening
# ---------------------------------------------------------------------------


def test_wave27f_p2p_security_nan_nonce_and_multipath_probe_hardening(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import struct

    import openprogram.operations.mesh.p2p_nat as p2p_nat

    # P1-2: _decode_packet strictly rejects NaN / Infinity JSON constants.
    nan_pkt = _MAGIC + struct.pack("!BB", _VERSION, _PKT_KEEPALIVE) + b'{"ts": NaN}'
    assert _decode_packet(nan_pkt) is None
    inf_pkt = _MAGIC + struct.pack("!BB", _VERSION, _PKT_KEEPALIVE) + b'{"ts": Infinity}'
    assert _decode_packet(inf_pkt) is None

    async def _run() -> None:
        a = _make_p2p_node(tmp_path, "a", "m27f")
        b = _make_p2p_node(tmp_path, "b", "m27f")
        c = _make_p2p_node(tmp_path, "c", "m27f")
        _pair(a, b, "m27f")
        _pair(a, c, "m27f")
        _pair(b, c, "m27f")

        pa = await a["p2p"].start(host="127.0.0.1", port=0)
        pb = await b["p2p"].start(host="127.0.0.1", port=0)
        pc = await c["p2p"].start(host="127.0.0.1", port=0)
        try:
            a["p2p"].register_peer_candidates(b["nid"], [("127.0.0.1", pb)])
            b["p2p"].register_peer_candidates(a["nid"], [("127.0.0.1", pa)])
            a["p2p"].register_peer_candidates(c["nid"], [("127.0.0.1", pc)])
            c["p2p"].register_peer_candidates(a["nid"], [("127.0.0.1", pa)])
            b["p2p"].register_peer_candidates(c["nid"], [("127.0.0.1", pc)])
            c["p2p"].register_peer_candidates(b["nid"], [("127.0.0.1", pb)])
            assert await a["p2p"].punch_peer(b["nid"], timeout_s=2.0) is not None
            assert await a["p2p"].punch_peer(c["nid"], timeout_s=2.0) is not None
            assert await b["p2p"].punch_peer(c["nid"], timeout_s=2.0) is not None

            # P1-1: Relayed 1-hop direct_hop gossip NEVER permits loopback candidate injection
            # even when the intermediary UDP socket runs on 127.0.0.1!
            gossip_bytes = json.dumps({
                "op": "gossip.endpoints",
                "ts": round(time.time(), 6),
                "candidates": [["127.0.0.1", 59999], ["198.51.100.77", 51820]],
                "peers": {c["nid"]: [["127.0.0.1", 59998], ["198.51.100.78", 51821]]},
            }).encode("utf-8")
            env_g = b["rpc"].crypto.encrypt_envelope(a["nid"], gossip_bytes, kind="gossip.endpoints")
            relayed_chunk = {
                "from_node_id": c["nid"],
                "to_node_id": a["nid"],
                "mesh_id": "m27f",
                "msg_id": "relay-gossip-1",
                "chunk_idx": 0,
                "total_chunks": 1,
                "data": json.dumps({
                    "kind": "direct_hop",
                    "hop": 1,
                    "origin": b["nid"],
                    "via": c["nid"],
                    "envelope": env_g,
                }).encode("utf-8"),
            }
            import base64

            relayed_chunk["chunk_b64"] = base64.b64encode(relayed_chunk.pop("data")).decode("ascii")
            signed_relayed = c["p2p"]._sign_packet_body(a["nid"], _PKT_DATA, relayed_chunk)
            await a["p2p"]._handle_data_chunk(signed_relayed, ("127.0.0.1", pc))
            b_cands = a["p2p"]._candidates.get(b["nid"], [])
            assert ("127.0.0.1", 59999) not in b_cands
            assert ("198.51.100.77", 51820) in b_cands
            assert ("127.0.0.1", 59998) not in a["p2p"]._candidates.get(c["nid"], [])
            assert ("198.51.100.78", 51821) in a["p2p"]._candidates.get(c["nid"], [])

            # P1-3: Wrong sender C observing ka_nonce in _PKT_KEEPALIVE_ACK cannot pop B's ka_nonce!
            ev_b = asyncio.Event()
            nonce_b = a["p2p"]._send_keepalive_ping(b["nid"], ("127.0.0.1", 1), event=ev_b)
            assert nonce_b is not None
            spoof_ack = c["p2p"]._sign_packet_body(
                a["nid"],
                _PKT_KEEPALIVE_ACK,
                {
                    "from_node_id": c["nid"],
                    "to_node_id": a["nid"],
                    "mesh_id": "m27f",
                    "ka_nonce": nonce_b,
                },
            )
            await a["p2p"]._handle_packet(_PKT_KEEPALIVE_ACK, spoof_ack, ("127.0.0.1", pc))
            assert nonce_b in a["p2p"]._ka_nonces
            assert not ev_b.is_set()

            # Genuine ACK from B resolves the nonce and sets ev_b.
            real_ack = b["p2p"]._sign_packet_body(
                a["nid"],
                _PKT_KEEPALIVE_ACK,
                {
                    "from_node_id": b["nid"],
                    "to_node_id": a["nid"],
                    "mesh_id": "m27f",
                    "ka_nonce": nonce_b,
                },
            )
            await a["p2p"]._handle_packet(_PKT_KEEPALIVE_ACK, real_ack, ("127.0.0.1", pb))
            assert nonce_b not in a["p2p"]._ka_nonces
            assert ev_b.is_set()

            # P2-9: Multipath probe keepalive (probe=True) from alternate port gets KEEPALIVE_ACK
            # WITHOUT silently migrating B's active direct route for A!
            with b["p2p"]._lock:
                orig_a_route = b["p2p"]._direct_peers[a["nid"]].addr
                orig_b_migrations = b["p2p"]._route_migrations
            probe_body = a["p2p"]._sign_packet_body(
                b["nid"],
                _PKT_KEEPALIVE,
                {"from_node_id": a["nid"], "mesh_id": "m27f", "ka_nonce": "probe-alt-1", "probe": True},
            )
            await b["p2p"]._handle_packet(_PKT_KEEPALIVE, probe_body, ("127.0.0.1", pa + 555))
            with b["p2p"]._lock:
                assert b["p2p"]._direct_peers[a["nid"]].addr == orig_a_route
                assert b["p2p"]._route_migrations == orig_b_migrations

            # P2-10: POST /api/mesh/p2p/probe-paths rejects string "force": "false" and non-list candidates
            app = FastAPI()
            _routes_mesh_fabric.register(app, coordinator=a["coord"])
            auth = OwnerAuthState.from_raw_token(
                bytes(range(32)),
                owner_principal_id="owner/install/0123456789abcdef",
                bind_host="127.0.0.1",
                port=18100,
                allowed_origins=frozenset({"http://127.0.0.1:18100"}),
            )
            hdrs = {
                "Host": "127.0.0.1:18100",
                "Origin": "http://127.0.0.1:18100",
                "Authorization": f"Bearer {auth.token}",
            }
            transport = httpx.ASGITransport(app=OwnerAuthMiddleware(app, auth))
            async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:18100") as cli:
                r_force = await cli.post("/api/mesh/p2p/probe-paths", json={"force": "false"}, headers=hdrs)
                assert r_force.status_code == 400
                r_cands = await cli.post(
                    "/api/mesh/p2p/probe-paths",
                    json={"node_id": b["nid"], "candidates": "not-a-list"},
                    headers=hdrs,
                )
                assert r_cands.status_code == 400

            # P2-11: ControlPlaneDaemons NAT change does not double-gossip / cause self-throttling.
            step_box = {"ip": "198.51.100.1"}
            monkeypatch.setattr(p2p_nat, "_stun_query_once_sync", lambda *_, **__: (step_box["ip"], 45000, 8.0))
            monkeypatch.setattr(p2p_nat, "discover_lan_ipv4", lambda: "127.0.0.1")
            monkeypatch.setattr(p2p_nat, "discover_global_ipv6_addresses", lambda: [])
            monkeypatch.setenv("OPENPROGRAM_DISABLE_P2P_AUTOSTART", "0")

            async def _noop_sync_all():
                return {}

            monkeypatch.setattr(a["coord"], "sync_all_peers", _noop_sync_all)
            nat1 = await a["p2p"].probe_nat_on_socket(stun_servers=[("203.0.113.1", 3478)], timeout_s=1.0)
            await a["p2p"].notify_endpoint_change(nat1)
            step_box["ip"] = "198.51.100.2"
            daemon = ControlPlaneDaemons(
                mesh_coordinator=a["coord"],
                mesh_sync_interval_s=0.0,
                p2p_probe_interval_s=0.0,
            )
            await daemon._sync_mesh_if_due()
            assert b["p2p"].stats()["gossip_throttled"] == 0
        finally:
            await a["p2p"].stop()
            await b["p2p"].stop()
            await c["p2p"].stop()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. State HA Hardening (Pooled PG Close Order, Post-Commit No-Retry, SQLite Commit Rollback, NaN Env)
# ---------------------------------------------------------------------------


def test_wave27f_relational_and_adapter_ha_hardening(monkeypatch: pytest.MonkeyPatch) -> None:
    # P2-12: _read_float_env rejects NaN / Inf cleanly.
    monkeypatch.setenv("OPENPROGRAM_TEST_FLOAT_W27F", "nan")
    assert _read_float_env("OPENPROGRAM_TEST_FLOAT_W27F", 30.0) == 30.0
    monkeypatch.setenv("OPENPROGRAM_TEST_FLOAT_W27F", "inf")
    assert _read_float_env("OPENPROGRAM_TEST_FLOAT_W27F", 30.0) == 30.0
    monkeypatch.setenv("OPENPROGRAM_TEST_FLOAT_W27F", "-inf")
    assert _read_float_env("OPENPROGRAM_TEST_FLOAT_W27F", 30.0) == 30.0

    # P1-4: _pooled_transaction closes broken connection BEFORE cm.__exit__ returns it to pool!
    events: list[str] = []

    class _OrderedMockConn(_FaultyMockPgConn):
        def close(self) -> None:
            events.append(f"close:{self.conn_id}")
            super().close()

    class _OrderedPool(_FaultInjectingPgPool):
        @contextlib.contextmanager
        def connection(self):
            with self._pool_lock:
                self._next_id += 1
                cid = self._next_id
                self.active_checkouts += 1
                fault = self._fault_queue.pop(0) if self._fault_queue else {}
                conn = _OrderedMockConn(
                    self._sqlite,
                    self._sql_lock,
                    cid,
                    self.sql_log,
                    autocommit=self._autocommit,
                    closed=bool(fault.get("closed", False)),
                    fail_exc=fault.get("fail_exc"),
                    fail_on_sql_substr=fault.get("fail_on_sql_substr"),
                )
                self.conns_created.append(conn)
            try:
                yield conn
            finally:
                events.append(f"exit:{cid}")
                with self._pool_lock:
                    self.active_checkouts -= 1

    pool = _OrderedPool(autocommit=True)
    store = RelationalStore(dialect="postgres", pool=pool, store_name="w27f_order")
    try:
        store.execute("CREATE TABLE items (id INTEGER PRIMARY KEY AUTOINCREMENT, v TEXT)")
        events.clear()
        pool.queue_fault(fail_exc=RuntimeError("connection reset by peer"), fail_on_sql_substr="BEGIN")
        with store.transaction():
            store.execute("INSERT INTO items (v) VALUES (?)", ("ok",))
        first_cid = pool.conns_created[-2].conn_id
        assert events.index(f"close:{first_cid}") < events.index(f"exit:{first_cid}")

        # P1-4 attempt == 1 transient failure in execute() also closes broken conn.
        pool.queue_fault(fail_exc=_PgErrorWithState("connection reset", "08006"))
        pool.queue_fault(fail_exc=_PgErrorWithState("connection reset", "08006"))
        with pytest.raises(_PgErrorWithState):
            store.execute("INSERT INTO items (v) VALUES (?)", ("fail-both",))
        assert pool.conns_created[-1].close_calls == 1
        assert pool.conns_created[-2].close_calls == 1

        # P1-5: _pooled_transaction RELEASE SAVEPOINT error still restores tx.depth!
        with store.transaction():
            with pytest.raises(RuntimeError, match="release fail"):
                with store.transaction():
                    pool.conns_created[-1]._fail_exc = RuntimeError("release fail")
                    pool.conns_created[-1]._fail_on_sql_substr = "RELEASE SAVEPOINT"
            assert store._tx_local.depth == 1
        assert store._tx_local.depth == 0
    finally:
        store.close()
        pool.close()

    # P1-5: Single-connection SQLite transaction() COMMIT failure rolls back & recovers cleanly.
    raw = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
    raw.row_factory = sqlite3.Row
    flaky = _FlakySqliteConn(raw)
    s_store = RelationalStore(
        dialect="sqlite", conn=flaky, store_name="w27f_commit", sqlite_lock_max_retries=0, sqlite_lock_base_delay_s=0.0
    )
    try:
        s_store.execute("CREATE TABLE t (v TEXT)")
        flaky.fail_rules.append(("COMMIT", sqlite3.OperationalError("commit disk error")))
        with pytest.raises(sqlite3.OperationalError, match="commit disk error"):
            with s_store.transaction():
                s_store.execute("INSERT INTO t (v) VALUES (?)", ("rolled-back",))
        assert s_store._in_tx is False
        assert s_store._tx_depth == 0
        # Store must NOT be wedged inside an open transaction:
        with s_store.transaction():
            s_store.execute("INSERT INTO t (v) VALUES (?)", ("clean-next",))
        assert [r["v"] for r in s_store.fetchall("SELECT v FROM t")] == ["clean-next"]
    finally:
        s_store.close()

    # P1-6: PostgresStateAdapter must NEVER retry publish() after commit() was attempted & dropped!
    class _CommitDropPool(_FaultInjectingPgPool):
        def __init__(self) -> None:
            super().__init__(autocommit=False)
            self.drop_next_commit = False

        @contextlib.contextmanager
        def connection(self):
            with self._pool_lock:
                self._next_id += 1
                cid = self._next_id
                self.active_checkouts += 1
                drop_c = self.drop_next_commit
                self.drop_next_commit = False
                conn = _FaultyMockPgConn(
                    self._sqlite, self._sql_lock, cid, self.sql_log, autocommit=False
                )
                orig_commit = conn.commit

                def _flaky_commit() -> None:
                    orig_commit()  # commits server-side first, then connection drops before client ACK!
                    if drop_c:
                        raise _PgErrorWithState("connection reset after commit", "08006")

                conn.commit = _flaky_commit  # type: ignore[method-assign]
                self.conns_created.append(conn)
            try:
                yield conn
            finally:
                with self._pool_lock:
                    self.active_checkouts -= 1

    cd_pool = _CommitDropPool()
    adapter = PostgresStateAdapter(pool=cd_pool, table_prefix="w27f_ps", clock=lambda: 1000.0)
    try:
        adapter._run_op(lambda _c: None)  # initialize schema cleanly
        cd_pool.drop_next_commit = True
        with pytest.raises(_PgErrorWithState, match="after commit"):
            adapter.publish("chan", "event-once")
        # Crucial invariant: drop during commit() did NOT retry publish(), so only 1 event exists!
        assert adapter.head_seq("chan") == 1
        assert adapter.pg_pool_retries == 0
    finally:
        adapter.close()
        cd_pool.close()


# ---------------------------------------------------------------------------
# 3. Text Tool-Calls Security & Runner Overflow/Mid-Turn Cooldown Hardening
# ---------------------------------------------------------------------------


def test_wave27f_text_tool_calls_security_and_runner_overflow_cooldown() -> None:
    offered = {"bash", "read"}

    # P1-7: Inline backticks, unclosed fences, 4-backtick outer fences, and tilde fences MUST return None.
    assert read_written_calls('Explain `<function=bash>{"command": "id"}</function>` inline.', offered) is None
    assert read_written_calls('Quote `<|python_tag|>{"name": "bash", "arguments": {"command": "id"}}`.', offered) is None
    assert read_written_calls('```xml\n<function=bash>{"command": "id"}</function>', offered) is None  # unclosed
    assert (
        read_written_calls(
            '````markdown\n```\nexample\n```\n<function=bash>{"command": "id"}</function>\n````',
            offered,
        )
        is None
    )
    assert read_written_calls('~~~\n<tool_call>{"name": "bash", "arguments": {"command": "id"}}</tool_call>\n~~~', offered) is None

    # Legitimate inline code BEFORE a real tool call still recovers the real call.
    real_after_inline = read_written_calls(
        'Checking `foo.py` now.\n<function=read>{"path": "foo.py"}</function>',
        offered,
    )
    assert real_after_inline is not None and real_after_inline.calls == [("read", {"path": "foo.py"})]

    # P1-8: Unhashable list name, deep RecursionError nesting, NaN/Inf JSON, >32 batch calls -> clean None!
    assert read_written_calls('<tool_call>{"name": ["bash"], "arguments": {}}</tool_call>', offered) is None
    deep = "[" * 1200 + "]" * 1200
    assert read_written_calls(f"<tool_call>{deep}</tool_call>", offered) is None
    assert read_written_calls('<tool_call>{"name": "bash", "arguments": {"x": NaN}}</tool_call>', offered) is None
    too_many = json.dumps([{"name": "read", "arguments": {"path": "a"}} for _ in range(40)])
    assert read_written_calls(f"<tool_call>{too_many}</tool_call>", offered) is None

    # P2-13: Reactive overflow compaction resets mid_turn compaction cooldown so no duplicate mid_turn runs.
    triggers: list[str] = []

    async def execute(_call_id, _args, _cancel, _on_update):
        return AgentToolResult(content=[TextContent(text="ok")])

    tool = AgentTool(
        name="read",
        label="read",
        description="read",
        parameters={"type": "object"},
        execute=execute,
    )
    req_count = 0

    def stream_fn(_model, _ctx, _opts):
        nonlocal req_count
        req_count += 1
        if req_count == 1:
            async def err_ev():
                yield EventError(
                    reason="error",
                    error=AssistantMessage(
                        content=[],
                        api="completion",
                        provider="fake",
                        model="stub",
                        stop_reason="error",
                        error_message="prompt is too long: 210000 tokens > 200000 maximum",
                        timestamp=1,
                    ),
                )

            return err_ev()
        if req_count == 2:
            msg = AssistantMessage(
                content=[ToolCall(id="c1", name="read", arguments={"path": "x"})],
                api="completion",
                provider="fake",
                model="stub",
                stop_reason="toolUse",
                timestamp=1,
            )
        else:
            msg = AssistantMessage(
                content=[TextContent(text="done")],
                api="completion",
                provider="fake",
                model="stub",
                stop_reason="stop",
                timestamp=1,
            )

        async def ok_ev():
            yield EventStart(partial=msg)
            yield EventDone(reason=msg.stop_reason, message=msg)

        return ok_ev()

    async def compact_turn(messages, trigger):
        triggers.append(trigger)
        return list(messages)

    async def _run_loop():
        stream = agent_loop(
            [UserMessage(content="go", timestamp=1)],
            AgentContext(tools=[tool], memory_prefetch=""),
            AgentLoopConfig(
                model=Model(
                    id="stub",
                    name="stub",
                    api="completion",
                    provider="fake",
                    base_url="https://example.invalid",
                ),
                convert_to_llm=lambda m: m,
                compact_turn=compact_turn,
            ),
            stream_fn=stream_fn,
        )
        async for _ in stream:
            pass
        return await stream.result()

    msgs = asyncio.run(asyncio.wait_for(_run_loop(), 10))
    assert msgs[-1].stop_reason == "stop"
    assert triggers == ["reactive"]
    assert not isinstance(_DirectPeerRoute(node_id="x", addr=("127.0.0.1", 1), rtt_ms=1.0, last_seen_at=0.0).rtt_ms, bool)
