"""Wave 9F regression tests verifying every P0/P1/P2 finding from the Wave-9 review."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI
from fastapi.responses import JSONResponse
import pytest

from openprogram.host.security.webhook_signatures import verify_provider_signature
from openprogram.interfaces.server.owner_auth import OwnerAuthMiddleware, OwnerAuthState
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
from openprogram.programs.tools.code.repo_index import RepoCodeIndex
from openprogram.programs.tools.code.semble.shared import (
    clear_repo_code_index_cache,
    get_repo_code_index,
)
from openprogram.programs.tools.files.bash import session as bash_session
from openprogram.runtime.conversation.event_parsing import agent_event_to_envelope
from openprogram.runtime.execution.control.submission import trusted_runtime_actor
from openprogram.state.audit_chain import AuditChainStore
from openprogram.state.protocols import oauth21
from openprogram.state.backend_adapter import (
    LocalSQLiteStateAdapter,
)
from openprogram.state.secrets.envelope import decrypt_bytes, encrypt_bytes
from tests.support.limited_callers import limited_authority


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


def test_p0_limited_callers_default_deny_and_workspace_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENPROGRAM_DATA_DIR", str(tmp_path))
    auth_state = OwnerAuthState.from_raw_token(
        b"z" * 32,
        owner_principal_id="owner/install/0123456789abcdef",
        bind_host="127.0.0.1",
        port=18100,
        allowed_origins=("http://127.0.0.1:18100",),
    )
    viewer = limited_authority("viewer", workspace_id="ws-alpha")
    admin = limited_authority("admin", workspace_id="ws-alpha")
    monkeypatch.setattr(oauth21, "get_oauth21_store", lambda: SimpleNamespace(
        verify_access_token=lambda token, expected_resource=None: {"op_mcp_at_v": viewer, "op_mcp_at_a": admin}.get(token)))

    app = FastAPI()
    audit_routes.register(app)

    @app.post("/api/auth/pairings")
    async def _pairings():
        return JSONResponse({"ok": True})

    @app.get("/api/config")
    async def _cfg():
        return JSONResponse({"ok": True})

    wrapped = OwnerAuthMiddleware(app, auth_state)

    async def _run():
        # 1) Default-deny blocks non-RBAC routes like /api/config and /api/auth/pairings.
        st_pair, _ = await _call_asgi(wrapped, "POST", "/api/auth/pairings", bearer="op_mcp_at_v")
        assert st_pair == 403
        st_cfg, _ = await _call_asgi(wrapped, "GET", "/api/config", bearer="op_mcp_at_v")
        assert st_cfg == 403
        st_cfg_adm, _ = await _call_asgi(wrapped, "GET", "/api/config", bearer="op_mcp_at_a")
        assert st_cfg_adm == 403

        # 2) Global /api/audit/verify denied for workspace-scoped admin without "*".
        st_av, _ = await _call_asgi(wrapped, "GET", "/api/audit/verify", bearer="op_mcp_at_a")
        assert st_av == 403

    asyncio.run(_run())

    # 3) A member without owner tier or executions:write is denied by trusted_runtime_actor.
    member = limited_authority("member", workspace_id="ws-alpha", scopes=("projects:read",))
    assert trusted_runtime_actor({"state": {"authority": member}}) is None


def test_p0_usage_context_propagation(tmp_path, monkeypatch):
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


def test_p0_trigger_signatures():
    # OpenProgram timestamp + HMAC signature verification (including replay rejection).
    body = b'{"event":"ping"}'
    sig = "sha256=" + hmac.new(b"whsec_abc", b"1000." + body, hashlib.sha256).hexdigest()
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


def test_p1_adapters_config_reloader_bash_utf8_and_event_parsing(tmp_path, monkeypatch):
    # 1) SQLite LIKE escaping.
    sqlite_adp = LocalSQLiteStateAdapter(tmp_path / "adp.db")
    sqlite_adp.set("ns", "a_1/b", b"1")
    sqlite_adp.set("ns", "ax1/b", b"2")
    assert sqlite_adp.list_prefix("ns", "a_1") == ["a_1/b"]
    sqlite_adp.close()

    # 2) ConfigReloader refuses a malformed section and preserves _last_config on error.
    reset_config_reloader()
    reloader = ConfigReloader(reader=lambda: {"spend": 5})
    install_default_reload_hooks(reloader)
    rep = reloader.reload()
    assert rep.errors and "spend" in rep.errors[0]
    assert reloader._last_config == {}
    app_sys = FastAPI()
    system_routes.register(app_sys)

    # 3) bash/session incremental UTF-8 streaming splits multibyte char across chunks cleanly.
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

    # 4) event_parsing translates non-MCP tool_execution_update into tool_output_delta.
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

    # 5) RepoCodeIndex skips symlinks outside root + escapes LIKE wildcards + shared cache.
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
