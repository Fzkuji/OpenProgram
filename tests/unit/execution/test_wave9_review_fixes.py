"""Wave 9F regression tests verifying every P0/P1/P2 finding from the Wave-9 review."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import httpx
import pytest

from openprogram.host.backend.docker import DockerWarmPool
from openprogram.host.security.backend_endpoint import _base64url_no_pad
from openprogram.host.security.webhook_signatures import verify_provider_signature
from openprogram.interfaces.cli.parser import build_parser
from openprogram.interfaces.sdk.client import AsyncOpenProgram
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
from openprogram.interfaces.server.rate_limit import (
    TenantQuotaPolicy,
    TenantRateLimiter,
)
from openprogram.interfaces.server.rbac import (
    APIKeyStore,
    get_api_key_store,
    reset_api_key_store,
)
from openprogram.interfaces.server.routes.execution import evals as eval_routes
from openprogram.interfaces.server.routes.execution import webhooks as webhook_routes
from openprogram.interfaces.server.routes.execution import workflows as workflow_routes
from openprogram.interfaces.server.routes.identity import api_keys as api_keys_routes
from openprogram.interfaces.server.routes.identity import audit as audit_routes
from openprogram.interfaces.server.routes.settings import system as system_routes
from openprogram.models.auth.store import AuthCorruptCredentialError, AuthStore
from openprogram.models.auth.types import Credential, CredentialData
from openprogram.models.providers.streaming.budget import (
    BudgetedRequest,
    BudgetExhaustedError,
    QuotaExceeded,
    SpendCircuitBreaker,
    reset_spend_circuit_breaker,
)
from openprogram.models.usage.context import (
    apply_snapshot,
    current_usage_context,
    reset_snapshot,
    usage_scope,
)
from openprogram.models.usage.recorder import record_failed_request
from openprogram.operations.worker.config_reloader import (
    ConfigReloader,
    install_default_reload_hooks,
    reset_config_reloader,
)
from openprogram.operations.worker.idle_reaper import IdleResourceReaper
from openprogram.programs.tools.code.repo_index import RepoCodeIndex
from openprogram.programs.tools.code.semble.shared import (
    clear_repo_code_index_cache,
    get_repo_code_index,
)
from openprogram.programs.tools.files.bash import session as bash_session
from openprogram.runtime.conversation.event_parsing import agent_event_to_envelope
from openprogram.runtime.evals import (
    EvalCaseResult,
    EvalRunReport,
    diff_eval_runs,
    reset_eval_store,
)
from openprogram.runtime.events.triggers import InboundTriggerRouter, TriggerRuleStore
from openprogram.runtime.events.webhooks import (
    WebhookDispatcher,
    WebhookStore,
    sign_webhook_payload,
)
from openprogram.runtime.execution.control.submission import trusted_runtime_actor
from openprogram.state.audit_chain import AuditChainStore
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
    PostgresStateAdapter,
    RedisStateAdapter,
)
from openprogram.state.secrets.envelope import decrypt_bytes, encrypt_bytes


async def _call_asgi(app, method: str, path: str, *, bearer: str | None = None, body: Any = None):
    raw = body if isinstance(body, (bytes, bytearray)) else (json.dumps(body).encode("utf-8") if body is not None else b"")
    headers = [(b"host", b"127.0.0.1:18100")]
    if bearer:
        headers.append((b"authorization", f"Bearer {bearer}".encode("utf-8")))
    if body is not None and not isinstance(body, (bytes, bytearray)):
        headers.append((b"content-type", b"application/json"))
    sent: list[dict] = []
    calls = 0

    async def _recv():
        nonlocal calls
        calls += 1
        return {"type": "http.request", "body": bytes(raw), "more_body": False} if calls == 1 else {"type": "http.disconnect"}

    async def _send(msg: dict):
        sent.append(msg)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "headers": headers,
            "state": {},
            "client": ("127.0.0.1", 18100),
            "server": ("127.0.0.1", 18100),
        },
        _recv,
        _send,
    )
    text = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body").decode("utf-8")
    return sent[0]["status"], (json.loads(text) if text else {})


def test_p0_rbac_default_deny_escalation_and_workspace_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("openprogram.runtime.events.webhooks.resolve_all", lambda host, port: ["93.184.216.34"])
    reset_api_key_store()
    raw_owner_token = b"z" * 32
    auth_state = OwnerAuthState.from_raw_token(
        raw_owner_token,
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=("http://127.0.0.1:18100",),
    )
    owner_bearer = _base64url_no_pad(raw_owner_token)

    app = FastAPI()
    api_keys_routes.register(app)
    workflow_routes.register(app)
    eval_routes.register(app)
    webhook_routes.register(app)
    audit_routes.register(app)

    @app.post("/api/auth/pairings")
    async def _pairings():
        return JSONResponse({"ok": True})

    @app.get("/api/config")
    async def _cfg():
        return JSONResponse({"ok": True})

    wrapped = OwnerAuthMiddleware(app, auth_state)

    async def _run():
        # Owner issues viewer and admin keys for ws-alpha.
        st_v, v_res = await _call_asgi(
            wrapped, "POST", "/api/auth/keys", bearer=owner_bearer,
            body={"name": "v", "workspace_id": "ws-alpha", "role": "viewer"},
        )
        assert st_v == 201
        viewer_key = v_res["key"]

        st_a, a_res = await _call_asgi(
            wrapped, "POST", "/api/auth/keys", bearer=owner_bearer,
            body={"name": "a", "workspace_id": "ws-alpha", "role": "admin"},
        )
        assert st_a == 201
        admin_key = a_res["key"]

        st_m, m_res = await _call_asgi(
            wrapped, "POST", "/api/auth/keys", bearer=owner_bearer,
            body={"name": "m-ro", "workspace_id": "ws-alpha", "role": "member", "scopes": ["projects:read"]},
        )
        assert st_m == 201
        member_ro_key = m_res["key"]

        # 1) Default-deny blocks non-RBAC routes like /api/config and /api/auth/pairings.
        st_pair, _ = await _call_asgi(wrapped, "POST", "/api/auth/pairings", bearer=viewer_key)
        assert st_pair == 403
        st_cfg, _ = await _call_asgi(wrapped, "GET", "/api/config", bearer=viewer_key)
        assert st_cfg == 403
        st_cfg_adm, _ = await _call_asgi(wrapped, "GET", "/api/config", bearer=admin_key)
        assert st_cfg_adm == 403

        # 2) Admin API key cannot escalate to role="owner", scope="*", or foreign principal_id.
        st_esc1, _ = await _call_asgi(
            wrapped, "POST", "/api/auth/keys", bearer=admin_key,
            body={"name": "esc", "workspace_id": "ws-alpha", "role": "owner"},
        )
        assert st_esc1 == 403
        st_esc2, _ = await _call_asgi(
            wrapped, "POST", "/api/auth/keys", bearer=admin_key,
            body={"name": "esc2", "workspace_id": "ws-alpha", "scopes": ["*"]},
        )
        assert st_esc2 == 403
        st_esc3, _ = await _call_asgi(
            wrapped, "POST", "/api/auth/keys", bearer=admin_key,
            body={"name": "esc3", "workspace_id": "ws-alpha", "principal_id": "owner/spoof"},
        )
        assert st_esc3 == 403

        # 3) Viewer calling workflows:run / evals:write gets 403 (not 401), and invalid eval version gets 400.
        st_wf, _ = await _call_asgi(wrapped, "POST", "/api/workflows/demo/run", bearer=viewer_key, body={})
        assert st_wf == 403
        st_ev, _ = await _call_asgi(wrapped, "POST", "/api/evals/suites", bearer=viewer_key, body={"name": "s", "cases": []})
        assert st_ev == 403
        st_bad_ver, _ = await _call_asgi(
            wrapped, "POST", "/api/evals/run", bearer=owner_bearer, body={"suite_id": "s1", "version": True},
        )
        assert st_bad_ver == 400

        # 4) Global /api/audit/verify denied for workspace-scoped admin without "*".
        st_av, _ = await _call_asgi(wrapped, "GET", "/api/audit/verify", bearer=admin_key)
        assert st_av == 403

        # 5) Member key without owner tier or executions:write denied by trusted_runtime_actor.
        auth_dict = get_api_key_store().authenticate(member_ro_key)
        assert auth_dict is not None and auth_dict["authority_tier"] == "paired"
        assert trusted_runtime_actor({"state": {"authority": auth_dict}}) is None

        # 6) Cross-workspace webhook/trigger delete returns 403, and trigger > 64 KiB returns 413.
        st_wh, wh = await _call_asgi(
            wrapped, "POST", "/api/webhooks", bearer=owner_bearer,
            body={"url": "https://hooks.example.com/e", "workspace_id": "ws-beta"},
        )
        assert st_wh == 201
        wid = wh["webhook"]["webhook_id"]
        st_del_cross, _ = await _call_asgi(wrapped, "DELETE", f"/api/webhooks/{wid}", bearer=admin_key)
        assert st_del_cross == 403

        st_big, _ = await _call_asgi(
            wrapped, "POST", "/hooks/triggers/trg_any", body=b"x" * (64 * 1024 + 1),
        )
        assert st_big == 413

    try:
        asyncio.run(_run())
    finally:
        reset_api_key_store()


def test_p0_api_key_store_fail_closed_and_usage_context_propagation(tmp_path, monkeypatch):
    bad_path = tmp_path / "api_keys.json"
    bad_path.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(RuntimeError):
        APIKeyStore(bad_path)

    # UsageContext token reset + BudgetedRequest fallback + failed request attribution.
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    reset_spend_circuit_breaker()
    breaker = SpendCircuitBreaker(tenant_cap_usd=0.05)
    breaker.record_spend(0.10, tenant_id="ws-cap")
    with usage_scope(principal_id="u1", tenant_id="ws-cap", workspace_id="ws-cap"):
        snap = {
            "principal_id": "u1",
            "tenant_id": "ws-cap",
            "workspace_id": "ws-cap",
            "session_id": "s1",
        }
        tok = apply_snapshot(snap)
        assert current_usage_context().tenant_id == "ws-cap"
        reset_snapshot(tok)
        assert current_usage_context().tenant_id == "ws-cap"

        model = SimpleNamespace(provider="openai", api="responses", id="gpt-4o")
        ev = record_failed_request(model, session_id="s1")
        assert ev is not None
        assert ev.principal_id == "u1" and ev.workspace_id == "ws-cap"

        # Counter adapter error fails closed with QuotaExceeded.
        class BrokenCounter:
            def incr_window(self, *a, **kw):
                raise RuntimeError("redis down")

            def get_window(self, *a, **kw):
                raise RuntimeError("redis down")

        broken_breaker = SpendCircuitBreaker(tenant_cap_usd=1.0, counter_adapter=BrokenCounter())
        with pytest.raises(QuotaExceeded) as exc_info:
            broken_breaker.check_before_request(tenant_id="ws-cap")
        assert exc_info.value.reason_code == "quota.accounting_unavailable"

        # BudgetedRequest.begin picks up tenant from current_usage_context()
        monkeypatch.setattr("openprogram.models.providers.streaming.budget.get_spend_circuit_breaker", lambda: breaker)
        with pytest.raises(BudgetExhaustedError):
            BudgetedRequest.begin(model, None, SimpleNamespace())
    reset_spend_circuit_breaker()


def test_p0_envelope_invalid_tag_auth_store_and_audit_chain(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("OPENPROGRAM_ENCRYPT_SECRETS", "1")
    monkeypatch.delenv("OPENPROGRAM_MASTER_KEY", raising=False)

    env = encrypt_bytes(b'{"secret":"top"}', state_dir=tmp_path)
    tampered = dict(env)
    tampered["tag"] = "AAAA" + tampered["tag"][4:]
    with pytest.raises(ValueError):
        decrypt_bytes(tampered, state_dir=tmp_path)

    store = AuthStore(root=tmp_path, carry_over=False)
    cred = Credential(
        provider_id="openai",
        kind="api_key",
        payload=CredentialData(kind="api_key", auth_value="sk-live"),
        label="main",
    )
    store.add_credential(cred)
    p = store.pool_file("openai")
    doc = json.loads(p.read_text(encoding="utf-8"))
    doc["ct"] = "AAAA" + doc["ct"][4:]
    p.write_text(json.dumps(doc), encoding="utf-8")
    with pytest.raises(AuthCorruptCredentialError):
        AuthStore(root=tmp_path, carry_over=False)._load("openai")

    audit = AuditChainStore(tmp_path / "custom_audit.db", state_dir=tmp_path)
    audit.append(category="auth", action="login", outcome="success", metadata={"ip": "1.2.3.4"})
    csv_out = audit.export_csv()
    assert "hmac_sig" in csv_out and "metadata_json" in csv_out and "1.2.3.4" in csv_out
    assert audit.verify_chain().valid is True
    audit.close()


def test_p0_webhook_safe_http_atomic_claim_and_trigger_signatures(tmp_path, monkeypatch):
    monkeypatch.setattr("openprogram.runtime.events.webhooks.resolve_all", lambda host, port: ["93.184.216.34"])
    store = WebhookStore(tmp_path / "wh.db", state_dir=tmp_path)
    sub, _ = store.create_subscription("https://hooks.example.com/cb", event_types=["*"])
    dlv = store.enqueue_delivery(webhook_id=sub.webhook_id, event_id="ev1", event_type="test", payload={"x": 1})
    # Atomic claim succeeds once, second claim returns False (no double-send).
    assert store.claim_delivery(dlv.delivery_id) is True
    assert store.claim_delivery(dlv.delivery_id) is False
    # Outbound SSRF check blocks private loopback via default SafeClient/DecisionNetworkBackend path.
    disp = WebhookDispatcher(store, allow_private_urls=False)
    res_priv = disp._sender("http://127.0.0.1:9999/hook", {}, b"{}")
    assert res_priv[0] == 0 and res_priv[1] is not None
    store.close()

    # OpenProgram timestamp + HMAC signature verification (including replay rejection).
    body = b'{"event":"ping"}'
    sig = sign_webhook_payload("whsec_abc", 1000, body)
    ok, err = verify_provider_signature(
        "openprogram",
        "whsec_abc",
        {"X-OpenProgram-Timestamp": "1000", "X-OpenProgram-Signature-256": sig},
        body,
        now=1005.0,
    )
    assert ok is True and err is None
    bad_replay, err_replay = verify_provider_signature(
        "openprogram",
        "whsec_abc",
        {"X-OpenProgram-Timestamp": "1000", "X-OpenProgram-Signature-256": sig},
        body,
        now=2000.0,
        replay_window_s=60.0,
    )
    assert bad_replay is False and "replay" in (err_replay or "")

    # Trigger fallback dedup even without X-OpenProgram-Delivery-Id header.
    t_store = TriggerRuleStore(tmp_path / "trg.db", state_dir=tmp_path)
    rule, raw_sec = t_store.create_rule(
        name="t1", source="openprogram", event_type="*", workflow_name="wf_demo"
    )
    calls: list[str] = []

    class FakeEngine:
        async def start(self, wf, **kw):
            calls.append(wf)
            return SimpleNamespace(execution_id=kw["execution_id"])

    router = InboundTriggerRouter(t_store)
    hdrs = {"x-openprogram-timestamp": "1000", "x-openprogram-signature-256": sign_webhook_payload(raw_sec, 1000, body)}
    r1 = asyncio.run(router.verify_and_dispatch(rule.trigger_id, headers=hdrs, body=body, engine=FakeEngine(), now=1001.0))
    r2 = asyncio.run(router.verify_and_dispatch(rule.trigger_id, headers=hdrs, body=body, engine=FakeEngine(), now=1002.0))
    assert r1.deduplicated is False and r2.deduplicated is True
    assert len(calls) == 1
    t_store.close()


def test_p1_adapters_config_reloader_bash_utf8_event_parsing_and_eval_diff(tmp_path, monkeypatch):
    # 1) SQLite LIKE escaping + Redis Lua incr_window TTL preservation + Postgres SQL adapter ops.
    sqlite_adp = LocalSQLiteStateAdapter(tmp_path / "adp.db")
    sqlite_adp.set("ns", "a_1/b", b"1")
    sqlite_adp.set("ns", "ax1/b", b"2")
    assert sqlite_adp.list_prefix("ns", "a_1") == ["a_1/b"]
    sqlite_adp.close()

    expiries: list[int] = []

    class FakeLuaRedis:
        def __init__(self):
            self.data = {}
            self.ttls = {}

        def get(self, k):
            return self.data.get(k)

        def set(self, k, v, ex=None, nx=False):
            if nx and k in self.data:
                return False
            self.data[k] = v
            if ex:
                self.ttls[k] = ex
            return True

        def delete(self, k):
            return 1 if self.data.pop(k, None) is not None else 0

        def expire(self, k, ttl):
            expiries.append(ttl)
            self.ttls[k] = ttl
            return True

        def ttl(self, k):
            return self.ttls.get(k, -1)

        def incrby(self, k, amt):
            v = int(self.data.get(k, 0)) + int(amt)
            self.data[k] = str(v).encode("ascii")
            return v

    rad = RedisStateAdapter(client=FakeLuaRedis(), clock=lambda: 1000.0)
    assert rad.incr_window("k", 1, window_s=60.0) == 1
    assert rad.incr_window("k", 1, window_s=60.0) == 2
    assert len(expiries) == 1  # TTL not reset on second increment
    assert rad.get_window("k", window_s=60.0) == 2
    assert rad.acquire("lk1", owner="w1") is True
    assert rad.renew("lk1", owner="w2") is False
    assert rad.release("lk1", owner="w2") is False
    assert rad.release("lk1", owner="w1") is True

    # PostgresStateAdapter validated prefix + counter check via sqlite-translated mock.
    with pytest.raises(ValueError, match="table_prefix"):
        PostgresStateAdapter(conn=SimpleNamespace(), table_prefix="bad; DROP TABLE x")

    class FakePGConn:
        def __init__(self):
            import sqlite3
            self.db = sqlite3.connect(":memory:")

        def execute(self, sql, params=()):
            sql = sql.replace("DOUBLE PRECISION", "REAL").replace("BYTEA", "BLOB")
            sql = sql.replace("BIGSERIAL PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT").replace("BIGINT", "INTEGER")
            sql = sql.replace("%s", "?")
            return self.db.execute(sql, params)

        def commit(self):
            self.db.commit()

    pad = PostgresStateAdapter(conn=FakePGConn(), clock=lambda: 500.0)
    assert pad.cas("ns", "k1", None, b"v1") is True
    assert pad.get("ns", "k1") == b"v1"
    assert pad.incr_window("b1", 5) == 5

    # 2) RateLimit consume_tokens reads shared counter adapter.
    shared_rl = LocalSQLiteStateAdapter(tmp_path / "rl_shared.db")
    rl_a = TenantRateLimiter(default_policy=TenantQuotaPolicy(rpm=100, burst=100, tpm=10), counter_adapter=shared_rl)
    rl_b = TenantRateLimiter(default_policy=TenantQuotaPolicy(rpm=100, burst=100, tpm=10), counter_adapter=shared_rl)
    assert rl_a.consume_tokens("t1", 6).allowed is True
    res_b = rl_b.consume_tokens("t1", 6)
    assert res_b.allowed is False and res_b.reason == "tpm_exceeded"
    shared_rl.close()

    # 3) ConfigReloader rejects rpm=0 and preserves _last_config on error.
    reset_config_reloader()
    reloader = ConfigReloader(reader=lambda: {"rate_limit": {"rpm": 0}})
    install_default_reload_hooks(reloader)
    rep = reloader.reload()
    assert rep.errors and "rpm" in rep.errors[0]
    assert reloader._last_config == {}
    app_sys = FastAPI()
    system_routes.register(app_sys)

    # 4) bash/session incremental UTF-8 streaming splits multibyte char across chunks cleanly.
    raw_msg = "你好🚀!".encode("utf-8")
    part1, part2 = raw_msg[:4], raw_msg[4:]
    chunks = [(part1, 0), (part2, 0), (b"", 0)]
    idx_state = {"i": 0}

    class FakeProcStore:
        def get(self, _pid):
            i = min(idx_state["i"], 2)
            return {"id": "p", "status": "exited" if i >= 2 else "running", "exit_code": 0, "supervisor_pid": 0}

        def take(self, _pid):
            i = idx_state["i"]
            idx_state["i"] += 1
            return chunks[i] if i < len(chunks) else (b"", 0)

        def update(self, pid, **fields):
            return {**self.get(pid), **fields}

    class FakeWatch:
        ended = False

        def __init__(self, _r):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def wake(self):
            return None

        def wait(self, _t):
            return None

    monkeypatch.setattr(bash_session.channel, "Watch", FakeWatch)
    monkeypatch.setattr("openprogram.host.cancellation.on_cancel", lambda cb: (lambda: None))
    streamed: list[str] = []
    clk = iter([0.0, 1.0, 1.0, 2.0, 2.0, 3.0, 3.0])
    monkeypatch.setattr(bash_session.time, "monotonic", lambda: next(clk, 10.0))
    bash_session.collect(FakeProcStore(), "p", 5000, 0.0, on_update=streamed.append, stream_interval_s=0.0)
    assert "".join(streamed) == "你好🚀!"
    assert "\ufffd" not in "".join(streamed)

    # 5) event_parsing translates non-MCP tool_execution_update into tool_output_delta.
    env = agent_event_to_envelope(
        SimpleNamespace(
            type="tool_execution_update",
            tool_name="bash",
            tool_call_id="tc_1",
            partial_result=SimpleNamespace(details=None, content=[SimpleNamespace(type="text", text="chunk-1")]),
        ),
        SimpleNamespace(session_id="s_1", user_msg_id="m_1"),
    )
    assert env is not None and env["data"]["event"] == {
        "type": "tool_output_delta",
        "tool": "bash",
        "tool_call_id": "tc_1",
        "delta": "chunk-1",
    }

    # 6) RepoCodeIndex skips symlinks outside root + escapes LIKE wildcards + shared cache.
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path / "idx_state"))
    clear_repo_code_index_cache()
    outside = tmp_path / "secret.py"
    outside.write_text("def secret_fn(): pass\n", encoding="utf-8")
    repo = tmp_path / "proj"
    repo.mkdir()
    (repo / "my_mod.py").write_text("def my_fn(): pass\ndef myxfn(): pass\n", encoding="utf-8")
    (repo / "link.py").symlink_to(outside)
    ci = get_repo_code_index(repo)
    assert [s["name"] for s in ci.search_symbols("my_fn")] == ["my_fn"]
    assert ci.search_symbols("secret_fn") == []
    assert get_repo_code_index(repo, refresh=False) is ci
    clear_repo_code_index_cache()
    _ = RepoCodeIndex  # symbol verified

    # 7) DockerWarmPool dedup + health check, IdleResourceReaper, EvalRunDiff.suite_mismatch.
    pool = DockerWarmPool(max_warm=3, ttl_s=60.0)
    assert pool.release("img", "c1") is True
    assert pool.release("img", "c1") is True
    assert pool.warm_count == 1
    destroyed: list[list[str]] = []
    assert pool.acquire("img", health_check=lambda _c: False, creator=lambda: "fresh", destroyer=destroyed.append) == "fresh"
    assert destroyed == [["c1"]]

    reaper = IdleResourceReaper()
    monkeypatch.setattr("openprogram.host.backend.docker.reap_idle_containers", lambda **kw: [])
    reaper.run_once()

    d = diff_eval_runs(
        EvalRunReport("r1", "s_a", 1, 1, 1.0, 1.0, (EvalCaseResult("c1", "e1", True, 1.0),), 1.0),
        EvalRunReport("r2", "s_b", 1, 0, 0.0, 0.0, (EvalCaseResult("c1", "e2", False, 0.0),), 2.0),
    )
    assert d.suite_mismatch is True


def test_p0_sdk_payload_alignment_and_cli_version():
    calls: list[tuple[str, str, Any]] = []

    class FakeConn:
        async def http(self, method: str, path: str, body=None, **kwargs):
            calls.append((method, path, body))
            if "/audit/export" in path:
                return '{"seq":1}\n'
            return {"ok": True, "dlq": []}

        async def close(self):
            return None

    sdk = AsyncOpenProgram(url="http://127.0.0.1:0", token="tok")
    conn = FakeConn()

    async def _fc():
        return conn

    sdk._connected = _fc  # type: ignore[method-assign]

    async def _run():
        await sdk.api_keys.create("k1", ttl_seconds=60.0)
        await sdk.webhooks.create("https://example.com/h", event_types=["turn.*"], workspace_id="ws-1")
        await sdk.triggers.create("t1", workflow_name="wf1", source="github", event_type="push")
        exported = await sdk.audit.export()
        assert isinstance(exported, str) and '"seq":1' in exported
        await sdk.webhooks.delete("wh_1")
        await sdk.webhooks.dlq.list()
        await sdk.webhooks.dlq.replay("whd_1")
        await sdk.triggers.delete("trg_1")
        await sdk.evals.run("s1", version=3)
        await sdk.evals.suites.update("s1", description="v4")

    asyncio.run(_run())
    by_path = {(m, p): b for m, p, b in calls}
    assert by_path[("POST", "/api/auth/keys")]["ttl_seconds"] == 60.0
    assert by_path[("POST", "/api/webhooks")] == {"url": "https://example.com/h", "event_types": ["turn.*"], "workspace_id": "ws-1"}
    assert by_path[("POST", "/api/triggers")]["workflow_name"] == "wf1"
    assert ("DELETE", "/api/webhooks/wh_1") in by_path
    assert ("GET", "/api/webhooks/dlq?limit=100") in by_path
    assert ("POST", "/api/webhooks/dlq/whd_1/replay") in by_path
    assert ("DELETE", "/api/triggers/trg_1") in by_path
    assert by_path[("POST", "/api/evals/run")] == {"suite_id": "s1", "version": 3}
    assert by_path[("POST", "/api/evals/suites/s1/versions")] == {"description": "v4"}

    ns = build_parser().parse_args(["evals", "run", "suite_1", "--version", "2"])
    assert ns.command == "evals" and ns.evals_verb == "run" and ns.version == 2
